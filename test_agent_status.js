/* 多智能体任务卡/事件订阅的前端竞态测试 (node --test, MA04/MA06/MA08/MA09)。
 *
 * 复用 test_course_frontend.js 的最小 DOM/vm 装配方式, 但时钟、请求和 EventSource
 * 全部由测试控制: 用假定时器复现迟到响应、取消中的刷新、继续响应串页、
 * 轮询瞬时失败与事件游标去重。只加载 web/coach.js, 不依赖课程页。
 */

const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const WEB = path.join(__dirname, "web");

function ctxStub() {
    return new Proxy({}, {
        get(target, prop) {
            if (prop === "createLinearGradient" || prop === "createRadialGradient") {
                return () => ({addColorStop() {}});
            }
            if (prop === "measureText") return () => ({width: 0});
            return () => {};
        },
        set() { return true; }
    });
}

function harness() {
    const registry = new Map();
    const calls = [];
    const routes = [];
    const sources = [];
    const notices = [];
    const timers = new Map();
    let timerSeq = 1;
    let now = 0;

    function makeElement(tag) {
        const element = {
            tagName: tag, id: "", children: [], textContent: "", value: "",
            hidden: false, disabled: false, className: "", dataset: {}, style: {},
            scrollTop: 0, scrollHeight: 0, clientHeight: 0,
            classList: {add() {}, remove() {}, toggle() {}, contains() { return false; }},
            append(...nodes) {
                for (const child of nodes) {
                    if (!child || typeof child !== "object") continue;
                    child.parentElement = element;
                    element.children.push(child);
                    if (child.id) registry.set(child.id, child);
                }
            },
            replaceChildren(...nodes) {
                element.children = [];
                element.append(...nodes);
            },
            insertBefore(child, reference) {
                if (!child || typeof child !== "object") return child;
                child.parentElement = element;
                const index = reference ? element.children.indexOf(reference) : -1;
                if (index >= 0) element.children.splice(index, 0, child);
                else element.children.push(child);
                if (child.id) registry.set(child.id, child);
                return child;
            },
            addEventListener() {}, removeEventListener() {}, focus() {}, click() {},
            setAttribute() {}, removeAttribute() {}, getAttribute() { return null; },
            hasAttribute() { return false; },
            querySelector(selector) {
                if (selector === ".empty") {
                    return element.children.find(child =>
                        String(child.className).includes("empty")) || null;
                }
                return null;
            },
            querySelectorAll() { return []; },
            closest() { return null; },
            remove() {
                if (!element.parentElement) return;
                const index = element.parentElement.children.indexOf(element);
                if (index >= 0) element.parentElement.children.splice(index, 1);
            },
            scrollIntoView() {},
            getBoundingClientRect() { return {left: 0, top: 0, width: 720, height: 720}; },
            getContext() { return ctxStub(); }
        };
        Object.defineProperty(element, "childNodes", {get: () => element.children});
        Object.defineProperty(element, "firstChild", {get: () => element.children[0] || null});
        Object.defineProperty(element, "nextSibling", {
            get() {
                if (!element.parentElement) return null;
                const index = element.parentElement.children.indexOf(element);
                return element.parentElement.children[index + 1] || null;
            }
        });
        return element;
    }

    const get = id => registry.get(id) || null;
    function seed(id, tag) {
        const element = makeElement(tag || "div");
        element.id = id;
        registry.set(id, element);
        return element;
    }

    // 两个视图的面板骨架: 其余 chrome (任务卡/停止按钮等) 由 coachEnsureChrome 建。
    for (const prefix of ["learn", "ws"]) {
        const section = makeElement("section");
        section.id = prefix + "-coach-panel";
        registry.set(section.id, section);
        const thread = seed(prefix + "-coach-thread", "div");
        section.append(thread);
        seed(prefix + "-coach-form", "form");
        seed(prefix + "-coach-question", "textarea");
        seed(prefix + "-coach-send", "button");
        seed(prefix + "-context-label", "span");
    }

    function schedule(fn, delay, repeat) {
        const id = timerSeq++;
        const wait = Math.max(0, Number(delay) || 0);
        timers.set(id, {fn, at: now + wait, repeat: repeat ? Math.max(1, wait) : 0});
        return id;
    }
    const fakeSetTimeout = (fn, delay, ...args) =>
        schedule(() => fn(...args), delay, false);
    const fakeSetInterval = (fn, delay, ...args) =>
        schedule(() => fn(...args), delay, true);
    const clearTimer = id => { timers.delete(id); };

    async function flush() {
        for (let i = 0; i < 20; i += 1) await Promise.resolve();
    }

    /* 按时间顺序推进假时钟; 每个回调后清空微任务, 让异步轮询/刷新跑完。 */
    async function advance(ms) {
        const target = now + Math.max(0, Number(ms) || 0);
        let guard = 0;
        while (guard++ < 10000) {
            let picked = null;
            for (const [id, timer] of timers) {
                if (timer.at > target) continue;
                if (!picked || timer.at < picked.timer.at
                        || (timer.at === picked.timer.at && id < picked.id)) {
                    picked = {id, timer};
                }
            }
            if (!picked) break;
            now = picked.timer.at;
            if (picked.timer.repeat) picked.timer.at = now + picked.timer.repeat;
            else timers.delete(picked.id);
            try { picked.timer.fn(); } catch (error) { /* 测试里不吞断言, 仅隔离定时器 */ }
            await flush();
        }
        now = target;
        await flush();
    }

    const api = async (route, body) => {
        calls.push({route, body});
        for (const item of routes) {
            if (!item.match(route)) continue;
            const out = typeof item.reply === "function"
                ? item.reply(route, body) : item.reply;
            return await out;
        }
        return {};
    };
    function on(match, reply) {
        // 后注册的规则优先: 测试可在同一路径上覆盖上一段响应。
        routes.unshift({
            match: typeof match === "string" ? route => route === match : match,
            reply
        });
    }

    class FakeEventSource {
        constructor(url) {
            this.url = url;
            this.listeners = {};
            this.closed = false;
            sources.push(this);
        }
        addEventListener(type, handler) { this.listeners[type] = handler; }
        close() { this.closed = true; }
        emit(type, seq, payload) {
            const handler = this.listeners[type];
            if (handler) handler({type, data: JSON.stringify({seq, type, payload})});
        }
    }

    const context = {
        console, setTimeout: fakeSetTimeout, clearTimeout: clearTimer,
        setInterval: fakeSetInterval, clearInterval: clearTimer,
        Date, Math, JSON, URLSearchParams, Promise, Error,
        location: {hash: "#coach"},
        document: {
            getElementById: get,
            createElement: tag => makeElement(tag),
            querySelector: () => null,
            querySelectorAll: () => [],
            addEventListener() {}
        },
        window: {addEventListener() {}},
        app: {overview: null, view: "coach"},
        node: (tag, contents, className) => {
            const element = makeElement(tag);
            if (contents != null) element.textContent = String(contents);
            if (className) element.className = className;
            return element;
        },
        api,
        notice(message, isError) { notices.push({message, isError}); },
        $: get,
        all: () => [],
        EventSource: FakeEventSource
    };
    context.globalThis = context;
    vm.createContext(context);
    vm.runInContext(fs.readFileSync(path.join(WEB, "coach.js"), "utf8"), context,
        {filename: "coach.js"});

    return {
        context, calls, notices, sources, on, advance, flush, get,
        panel: () => vm.runInContext("coachPanel", context),
        clearTimers: () => timers.clear()
    };
}

function textOf(element) {
    const parts = [];
    const walk = node => {
        if (!node || typeof node !== "object") return;
        if (node.textContent) parts.push(String(node.textContent));
        for (const child of node.children || []) walk(child);
    };
    walk(element);
    return parts.join(" ");
}

function findButton(root, label) {
    if (!root) return null;
    for (const child of root.children || []) {
        if (child.tagName === "button" && child.textContent === label) return child;
        const found = findButton(child, label);
        if (found) return found;
    }
    return null;
}

function assistantTurns(h, prefix) {
    const thread = h.get(prefix + "-coach-thread");
    assert.ok(thread, "面板线程容器应当存在");
    return thread.children.filter(el => String(el.className).includes("assistant"));
}

function setupPanel(h, options) {
    const prefix = (options && options.prefix) || "learn";
    h.context.coachBind(prefix);
    const panel = h.panel();
    panel.thread = options && options.thread === null ? null
        : {thread_id: (options && options.thread) || "thr-1"};
    panel.sessionKey = panel.thread ? panel.thread.thread_id : "";
    panel.taskId = options && Object.prototype.hasOwnProperty.call(options, "task")
        ? options.task : "task-1";
    panel.taskRevision = (options && options.revision) || 1;
    panel.taskRevisions = {};
    if (panel.taskId) panel.taskRevisions[panel.taskId] = panel.taskRevision;
    if (options && options.run) {
        panel.runId = options.run;
        panel.subscribedRunId = options.run;
        panel.subscribedThread = panel.thread ? panel.thread.thread_id : "";
    }
    return panel;
}

function dispose(h) {
    h.context.coachStopStream();
    h.context.coachStopWatch();
    h.clearTimers();
}

const ACTIVE_DETAIL = {
    task: {task_id: "task-1", status: "running", revision: 2, goal: "做一节吃子课",
        current_run_id: "run-1"},
    runs: [{run_id: "run-1", status: "running"}],
    completion: {missing: []}
};

test("迟到的旧任务详情不能把已取消卡片改回运行中或重绑旧 Run", async t => {
    const h = harness();
    t.after(() => dispose(h));
    setupPanel(h, {task: "task-1", revision: 5, run: "run-new"});
    const pending = [];
    h.on(route => route === "/coach/tasks/task-1",
        () => new Promise(resolve => pending.push(resolve)));

    const oldRequest = h.context.coachRefreshTaskCard();
    const newRequest = h.context.coachRefreshTaskCard();
    assert.equal(pending.length, 2);

    pending[1]({task: {task_id: "task-1", status: "cancelled", revision: 6,
        goal: "做一节吃子课", current_run_id: "run-new"}, completion: {missing: []}});
    await newRequest;
    let card = h.get("learn-task-card");
    assert.ok(textOf(card).includes("已取消"));

    pending[0]({task: {task_id: "task-1", status: "running", revision: 7,
        goal: "做一节吃子课", current_run_id: "run-old"},
        runs: [{run_id: "run-old", status: "running"}], completion: {missing: []}});
    await oldRequest;

    card = h.get("learn-task-card");
    assert.ok(textOf(card).includes("已取消"), "终态卡片不能被旧响应改回");
    assert.equal(h.panel().terminalTasks["task-1"], "cancelled");
    assert.equal(h.panel().subscribedRunId, "run-new", "不能重绑旧 Run");
    assert.equal(h.sources.length, 0, "旧 Run 不应新开事件流");

    // 即使这是最新一次请求, 活动快照也不能回滚已锁存的终态。
    h.on(route => route === "/coach/tasks/task-1",
        {task: {task_id: "task-1", status: "running", revision: 8,
            goal: "做一节吃子课", current_run_id: "run-old"},
        runs: [{run_id: "run-old", status: "running"}], completion: {missing: []}});
    await h.context.coachRefreshTaskCard();
    assert.ok(textOf(h.get("learn-task-card")).includes("已取消"));
    assert.equal(h.sources.length, 0);
});

test("较旧修订的活动快照不会回退任务卡或改绑更早的 Run", async t => {
    const h = harness();
    t.after(() => dispose(h));
    setupPanel(h, {task: "task-1", revision: 5, run: "run-new"});
    let calls = 0;
    h.on(route => route === "/coach/tasks/task-1", () => {
        calls += 1;
        if (calls === 1) {
            return {task: {task_id: "task-1", status: "running", revision: 5,
                goal: "做一节吃子课", current_run_id: "run-new"},
            runs: [{run_id: "run-new", status: "running"}], completion: {missing: []}};
        }
        return {task: {task_id: "task-1", status: "running", revision: 4,
            goal: "做一节吃子课", current_run_id: "run-old"},
        runs: [{run_id: "run-old", status: "running"}], completion: {missing: []}};
    });

    await h.context.coachRefreshTaskCard();
    assert.equal(h.sources.length, 1);
    assert.match(h.sources[0].url, /run-new/);
    await h.context.coachRefreshTaskCard();

    const card = h.get("learn-task-card");
    assert.ok(textOf(card).includes("修订 v5"), "修订号不能回退");
    assert.equal(h.panel().taskRevision, 5);
    assert.equal(h.panel().subscribedRunId, "run-new");
    assert.equal(h.sources.length, 1, "不应订阅更早的 Run");
});

test("取消请求发出后, 在途活动刷新仍保持取消中且不能重新启用停止", async t => {
    const h = harness();
    t.after(() => dispose(h));
    setupPanel(h, {task: "task-1", revision: 2});
    let detail = ACTIVE_DETAIL;
    h.on(route => route === "/coach/tasks/task-1", () => detail);
    let resolveCancel = null;
    h.on("/coach/tasks/task-1/cancel",
        () => new Promise(resolve => { resolveCancel = resolve; }));

    await h.context.coachRefreshTaskCard();
    let stop = findButton(h.get("learn-task-card"), "停止");
    assert.ok(stop, "进行中的任务应有停止按钮");
    assert.equal(stop.disabled, false);

    const clicked = stop.onclick();
    await h.flush();
    let cancelling = findButton(h.get("learn-task-card"), "取消中…");
    assert.ok(cancelling, "发出取消后应显示取消中…");
    assert.equal(cancelling.disabled, true);

    // 取消响应还没回来时, 一次在途刷新返回活动快照: 按钮仍须禁用。
    await h.context.coachRefreshTaskCard();
    cancelling = findButton(h.get("learn-task-card"), "取消中…");
    assert.ok(cancelling);
    assert.equal(cancelling.disabled, true);
    assert.equal(findButton(h.get("learn-task-card"), "停止"), null);

    detail = {task: {task_id: "task-1", status: "cancelled", revision: 3,
        goal: "做一节吃子课", current_run_id: "run-1"}, completion: {missing: []}};
    resolveCancel({task: detail.task});
    await clicked;
    await h.flush();

    const card = h.get("learn-task-card");
    assert.ok(textOf(card).includes("已取消"));
    assert.equal(findButton(card, "取消中…"), null);
    assert.equal(findButton(card, "停止"), null);
    assert.equal(h.panel().cancellingTasks["task-1"], undefined);

    // 终态之后迟到的活动快照不能把停止按钮带回来。
    detail = ACTIVE_DETAIL;
    await h.context.coachRefreshTaskCard();
    assert.ok(textOf(h.get("learn-task-card")).includes("已取消"));
    assert.equal(findButton(h.get("learn-task-card"), "停止"), null);
});

test("切面板后迟到的继续响应不会在新面板追加气泡或订阅 Run", async t => {
    const h = harness();
    t.after(() => dispose(h));
    setupPanel(h, {task: "task-1", revision: 3});
    h.context.coachRenderTaskCard({
        task: {task_id: "task-1", status: "partial", revision: 3, goal: "做一节吃子课"},
        completion: {missing: []}
    });
    let resolveResume = null;
    h.on("/coach/tasks/task-1/resume",
        () => new Promise(resolve => { resolveResume = resolve; }));

    const resume = findButton(h.get("learn-task-card"), "继续");
    assert.ok(resume, "部分完成的任务应有继续按钮");
    const clicked = resume.onclick();
    await h.flush();

    h.context.coachBind("ws", "general");
    resolveResume({task_id: "task-1", run_id: "run-late", status: "running", resumed: true});
    await clicked;
    await h.flush();

    assert.equal(h.sources.length, 0, "迟到继续响应不能开事件流");
    assert.equal(assistantTurns(h, "ws").length, 0, "不能往新面板追加假气泡");
    assert.equal(h.panel().runId, "");
    assert.equal(h.panel().taskId, "");
});

test("继续接口返回 resumed:false 时不追加假气泡也不重复订阅", async t => {
    const h = harness();
    t.after(() => dispose(h));
    const panel = setupPanel(h, {task: "task-1", revision: 3});
    h.context.coachRenderTaskCard({
        task: {task_id: "task-1", status: "partial", revision: 3, goal: "做一节吃子课"},
        completion: {missing: []}
    });
    panel.subscribedRunId = "run-live";
    panel.subscribedThread = "thr-1";
    panel.runId = "run-live";
    panel.sending = true;
    const liveBubble = h.context.coachAppend("", false);
    h.context.coachStream("run-live", liveBubble);
    assert.equal(h.sources.length, 1);

    let detail = {task: {task_id: "task-1", status: "running", revision: 4,
        goal: "做一节吃子课", current_run_id: "run-live"},
    runs: [{run_id: "run-live", status: "running"}], completion: {missing: []}};
    h.on(route => route === "/coach/tasks/task-1", () => detail);
    h.on("/coach/tasks/task-1/resume",
        {task_id: "task-1", run_id: "run-live", status: "running", resumed: false});

    const before = assistantTurns(h, "learn").length;
    const resume = findButton(h.get("learn-task-card"), "继续");
    assert.ok(resume);
    await resume.onclick();
    await h.flush();

    assert.equal(assistantTurns(h, "learn").length, before, "不能追加假气泡");
    assert.equal(h.sources.length, 1, "不能重复订阅同一 Run");
    assert.equal(h.panel().runId, "run-live");
    const card = h.get("learn-task-card");
    assert.ok(textOf(card).includes("进行中"), "应刷新现有卡片而不是开新 Run");
    assert.equal(findButton(card, "继续"), null);
});

test("等待用户时显示问题原文, 审核与取消使用不同终态文案", t => {
    const h = harness();
    t.after(() => dispose(h));
    h.context.coachBind("learn");

    const waiting = h.context.coachAppend("", false);
    h.context.coachHandleEvent(waiting, {type: "task.waiting",
        payload: {reason: "waiting_user", question: "你每天能学多久?"}});
    assert.match(waiting._status.textContent, /你每天能学多久/);
    assert.match(textOf(waiting), /你每天能学多久/);

    const review = h.context.coachAppend("", false);
    h.context.coachHandleEvent(review, {type: "run.finished",
        payload: {status: "awaiting_review"}});
    assert.match(review._status.textContent, /审核/);
    assert.doesNotMatch(review._status.textContent, /补充信息/);
    assert.doesNotMatch(String(review.textContent), /补充信息/);

    const cancelled = h.context.coachAppend("", false);
    h.context.coachHandleEvent(cancelled, {type: "run.finished",
        payload: {status: "cancelled"}});
    assert.match(cancelled._status.textContent, /取消/);
    assert.doesNotMatch(String(cancelled.textContent), /教练没有给出结论/);
    assert.notEqual(review._status.textContent, cancelled._status.textContent);
});

test("coachPoll 瞬时失败后重试, 重复/乱序事件只应用一次且游标不后退", async t => {
    const h = harness();
    t.after(() => dispose(h));
    h.context.coachBind("learn");
    const bubble = h.context.coachAppend("", false);
    let attempts = 0;
    h.on(route => route.startsWith("/coach/runs/run-1/events"), () => {
        attempts += 1;
        if (attempts === 1) throw new Error("connection reset");
        if (attempts === 2) {
            return {events: [
                {seq: 1, type: "model.delta", payload: {content: "A"}},
                {seq: 1, type: "model.delta", payload: {content: "X"}},
                {seq: 2, type: "model.delta", payload: {content: "B"}}
            ]};
        }
        return {events: [
            {seq: 2, type: "model.delta", payload: {content: "X2"}},
            {seq: 1, type: "model.delta", payload: {content: "OLD"}},
            {seq: 3, type: "model.delta", payload: {content: "C"}}
        ]};
    });

    h.context.coachPoll("run-1", bubble, 0);
    await h.advance(700);
    assert.equal(attempts, 1);
    assert.ok(h.panel().poll, "一次瞬时失败后轮询应继续重试");
    assert.equal(bubble.textContent, "");

    await h.advance(1400);
    assert.equal(attempts, 2);
    assert.equal(h.calls[1].route, "/coach/runs/run-1/events?since=0",
        "失败时应保留原游标补拉");
    assert.equal(bubble.textContent, "AB");

    await h.advance(700);
    assert.equal(attempts, 3);
    assert.equal(h.calls[2].route, "/coach/runs/run-1/events?since=2",
        "成功应用后游标应前进");
    assert.equal(bubble.textContent, "ABC", "重复与旧序号事件不能重复应用");
});

test("回到同一面板时进行中的同一 Run 会重新订阅事件流", async t => {
    const h = harness();
    t.after(() => dispose(h));
    h.on(route => route === "/coach/tasks/task-1", {
        task: {task_id: "task-1", status: "running", revision: 2,
            goal: "做一节吃子课", current_run_id: "run-1"},
        runs: [{run_id: "run-1", status: "running"}],
        completion: {missing: []}
    });
    const panel = setupPanel(h, {task: "task-1", revision: 2, run: "run-1"});
    panel.subscribedThread = "thr-1";

    // 切走再回来: coachBind 停掉了旧流, 但存档里仍是同一 task/run。
    h.context.coachBind("ws", "general");
    h.context.coachBind("learn");
    await h.flush();

    assert.equal(h.sources.length, 1, "回到面板应重新打开事件流");
    assert.match(h.sources[0].url, /run-1/);
    assert.equal(h.panel().subscribedThread, "thr-1");

    // 同一 Run ID 出现在另一条 Thread: 不能当作已订阅。
    h.context.coachStopStream();
    const restored = h.panel();
    restored.runId = "run-1";
    restored.subscribedRunId = "run-1";
    restored.subscribedThread = "thr-other";
    restored.thread = {thread_id: "thr-1"};
    restored.sessionKey = "thr-1";
    await h.context.coachRefreshTaskCard();
    assert.equal(h.sources.length, 2, "不同 Thread 的同名 Run 需要重新订阅");
    assert.match(h.sources[1].url, /run-1/);
});

test("失败与部分完成任务卡展示 task.error 原因", t => {
    const failed = harness();
    t.after(() => dispose(failed));
    failed.context.coachBind("learn");
    failed.context.coachRenderTaskCard({
        task: {task_id: "task-1", status: "failed", revision: 3,
            goal: "做一节吃子课", error: "上游 429 限流, 已停止"},
        completion: {missing: ["course_version"]}
    });
    assert.ok(textOf(failed.get("learn-task-card")).includes("上游 429 限流, 已停止"));

    const partial = harness();
    t.after(() => dispose(partial));
    partial.context.coachBind("learn");
    partial.context.coachRenderTaskCard({
        task: {task_id: "task-2", status: "partial", revision: 1,
            goal: "做一节吃子课", error: "验证未通过: 缺少棋形证据"},
        completion: {missing: []}
    });
    assert.ok(textOf(partial.get("learn-task-card"))
        .includes("验证未通过: 缺少棋形证据"));

    const review = harness();
    t.after(() => dispose(review));
    review.context.coachBind("learn");
    review.context.coachRenderTaskCard({
        task: {task_id: "task-3", status: "needs_review", revision: 1,
            goal: "做一节吃子课", error: "来源待核实, 需要人工确认"},
        completion: {missing: []}
    });
    assert.ok(textOf(review.get("learn-task-card"))
        .includes("来源待核实, 需要人工确认"));
});

test("停止生成按钮在取消请求成功后保持禁用, 请求失败才恢复", async t => {
    const h = harness();
    t.after(() => dispose(h));
    setupPanel(h, {task: "", run: "run-1"});
    h.context.coachSetBusyVisible(true);
    const stop = h.get("learn-stop-generation");
    assert.ok(stop, "面板应创建停止生成按钮");
    assert.equal(stop.disabled, false);

    let calls = 0;
    let resolveCancel = null;
    h.on(route => route === "/coach/runs/run-1/cancel", () => {
        calls += 1;
        if (calls === 1) return new Promise(resolve => { resolveCancel = resolve; });
        throw new Error("network down");
    });

    const first = stop.onclick();
    await h.flush();
    assert.equal(stop.disabled, true);
    resolveCancel({});
    await first;
    assert.equal(stop.disabled, true, "取消请求成功后按钮不能立刻恢复");
    assert.equal(stop.textContent, "正在停止…");

    h.context.coachSetBusyVisible(true);   // 模拟下一个 Run 开始
    assert.equal(stop.disabled, false);
    await stop.onclick();
    await h.flush();
    assert.equal(stop.disabled, false, "取消请求失败后应恢复可重试");
    assert.equal(stop.textContent, "停止生成");
});
