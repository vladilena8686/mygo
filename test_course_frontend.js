/* 课件播放器与教练侧栏的前端逻辑测试 (node --test)。
 *
 * 不引入浏览器依赖: 用一个最小的 DOM 替身把 course.js / coach.js 跑起来,
 * 验证路由、数据加载、棋盘动作与学习事件的请求体。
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

function makeElement(tag) {
    return {
        tagName: tag, children: [], textContent: "", value: "", hidden: false,
        className: "", dataset: {}, style: {}, scrollTop: 0,
        classList: {add() {}, remove() {}, toggle() {}, contains() { return false; }},
        append(...nodes) { this.children.push(...nodes); },
        replaceChildren(...nodes) { this.children = nodes; },
        addEventListener() {}, removeEventListener() {}, focus() {}, click() {},
        setAttribute() {}, removeAttribute() {}, getAttribute() { return null; },
        hasAttribute() { return false; },
        querySelector() { return null; }, querySelectorAll() { return []; },
        closest() { return null; }, remove() {}, insertBefore() {}, scrollIntoView() {},
        getBoundingClientRect() { return {left: 0, top: 0, width: 720, height: 720}; },
        getContext() { return ctxStub(); }
    };
}

/* 假时钟: 轮询测试不允许真实等待; 测试按需推进到下一个 setTimeout。
 * 每个回调之后排空微任务, 让 await api(...) 的续体真正跑到下一个等待点。 */
function fakeClock() {
    let now = 0;
    let seq = 0;
    const timers = new Map();
    return {
        setTimeout(fn, delay, ...args) {
            const id = ++seq;
            timers.set(id, {id, fn, args, at: now + Math.max(0, Number(delay) || 0)});
            return id;
        },
        clearTimeout(id) { timers.delete(id); },
        pending() { return timers.size; },
        async advance(ms) {
            now += Math.max(0, Number(ms) || 0);
            for (let guard = 0; guard < 1000; guard += 1) {
                let next = null;
                for (const timer of timers.values()) {
                    if (timer.at > now) continue;
                    if (!next || timer.at < next.at
                            || (timer.at === next.at && timer.id < next.id)) {
                        next = timer;
                    }
                }
                if (!next) return;
                timers.delete(next.id);
                next.fn(...next.args);
                await settle();
            }
            throw new Error("假时钟没有结算完");
        }
    };
}

function deferred() {
    let resolve;
    let reject;
    const promise = new Promise((done, fail) => { resolve = done; reject = fail; });
    return {promise, resolve, reject};
}

async function settle(rounds = 30) {
    for (let i = 0; i < rounds; i += 1) await Promise.resolve();
}

/* 起一个前端运行环境: 返回 {context, registry, calls}。 */
function harness(responses, options = {}) {
    const clock = options.timers || null;
    const registry = new Map();
    const calls = [];
    const get = id => {
        if (!registry.has(id)) registry.set(id, makeElement("div"));
        return registry.get(id);
    };
    const api = async (route, body) => {
        calls.push({route, body});
        for (const item of responses) {
            if (item.match(route)) return typeof item.reply === "function"
                ? item.reply(route, body) : item.reply;
        }
        return {};
    };
    class Board {
        constructor(id, onPick) { this.canvas = get(id); this.onPick = onPick; this.markers = []; }
        render(state, config = {}) {
            this.state = state;
            this.markers = config.markers || [];
            this.playable = Boolean(config.playable);
        }
    }
    const context = {
        console, setTimeout: clock ? clock.setTimeout : setTimeout,
        clearTimeout: clock ? clock.clearTimeout : clearTimeout,
        setInterval, clearInterval,
        Date, Math, JSON, URLSearchParams, Promise, Error,
        location: {hash: "#courses"},
        document: {
            getElementById: get,
            createElement: tag => makeElement(tag),
            querySelector: () => null,
            querySelectorAll: () => [],
            addEventListener() {}
        },
        window: {addEventListener() {}},
        app: {overview: null, view: "courses"},
        node: (tag, contents, className) => {
            const element = makeElement(tag);
            if (contents != null) element.textContent = String(contents);
            if (className) element.className = className;
            return element;
        },
        api, notice() {},   // 不再替 enable 兜底: course.js 必须自带 helper (浏览器里没有全局 enable)
        $: id => get(id),
        all: selector => [],
        Board,
        columns: "ABCDEFGHJKLMNOPQRST",
        EventSource: class {
            constructor() { this.listeners = {}; }
            addEventListener(type, handler) { this.listeners[type] = handler; }
            close() {}
        }
    };
    context.globalThis = context;
    vm.createContext(context);
    for (const file of ["coach.js", "course.js"]) {
        vm.runInContext(fs.readFileSync(path.join(WEB, file), "utf8"), context, {filename: file});
    }
    return {context, registry, calls, get, clock};
}

const COURSE_PACKET = {
    course_id: "capture-beginner", version: 1, title: "吃子入门", goal: "学会找最后一口气",
    lessons: [{
        lesson_id: "lesson-01", title: "吃子入门",
        slides: [
            {slide_id: "slide-01", type: "concept", title: "先认识气", board_ref: "board-atari-01",
             narration: "找到最后一口气", concept_ids: ["liberties"],
             steps: [{id: "step-01", action: "highlight_group", target_ref: "group-black-01"}],
             completion: {kind: "viewed_steps", step_ids: ["step-01"]}},
            {slide_id: "slide-06", type: "exercise", title: "自己提一次子", board_ref: "board-exercise-01",
             narration: "黑棋在 F4", concept_ids: ["capture"],
             steps: [{id: "step-01", action: "mark_liberties", target_ref: "F4"}],
             completion: {kind: "answered", step_ids: ["step-01"]}}
        ]
    }],
    materials: {
        "board-atari-01": {
            sgf: "(;GM[1]SZ[9])", turn: "w",
            position: {size: 9, board: [[0]], turn: "w", captured: 0, stones: 4, moves: []},
            targets: {"group-black-01": {coord: "D6", color: "b", stones: ["D6"],
                liberties: ["D5"], liberty_count: 1}},
            notes: [{note_id: "note-liberty", coord: "D5", text: "最后一口气"}],
            variations: [{variation_id: "variation-fill-last", moves: ["D5"], expect_captures: 1,
                states: [{size: 9, board: [[0]], captured: 0, stones: 4, moves: []},
                    {size: 9, board: [[0]], captured: 1, stones: 4, moves: []}]}]
        },
        "board-exercise-01": {
            sgf: "(;GM[1]SZ[9])", turn: "w",
            position: {size: 9, board: [[0]], turn: "w", captured: 0, stones: 4, moves: []},
            targets: {}, notes: [], variations: []
        }
    }
};

const ENROLL_PACKET = {
    enrollment: {enrollment_id: "enr-1", course_id: "capture-beginner", course_version: 1},
    activity: {activity_id: "act-1", payload: {slide_id: "slide-01"}},
    course: COURSE_PACKET
};

test("课程列表按接口返回渲染卡片", async () => {
    const h = harness([
        {match: route => route === "/courses",
         reply: {courses: [{course_id: "capture-beginner", version: 1, title: "吃子入门",
             goal: "学会找最后一口气", status: "ready", slides: 8, lessons: 1}]}}
    ]);
    await h.context.loadCourses();
    const cards = h.get("courses-list").children;
    assert.equal(cards.length, 1);
    assert.equal(cards[0].children[0].textContent, "吃子入门");
    assert.equal(h.context.app.course.courses.length, 1);
});

test("课程卡删除按钮两步确认后删整课", async () => {
    const h = harness([
        {match: route => route === "/courses",
         reply: {courses: [{course_id: "capture-beginner", version: 1, title: "吃子入门",
             goal: "学会找最后一口气", status: "ready", slides: 8, lessons: 1}]}},
        {match: route => route.endsWith("/delete"),
         reply: {deleted: true, course_id: "capture-beginner", versions: [1]}}
    ]);
    await h.context.loadCourses();
    const card = h.get("courses-list").children[0];
    const remove = card.children.at(-1).children.find(child => child.textContent === "删除");
    assert.ok(remove, "课程卡应当有删除按钮");
    await remove.onclick();                       // 第一次点: 只进入确认态, 不能删
    assert.equal(remove.textContent, "确认删除整课?");
    assert.ok(!h.calls.some(call => call.route.endsWith("/delete")));
    await remove.onclick();                       // 第二次点: 真正删整课
    const post = h.calls.find(call => call.route === "/courses/capture-beginner/delete");
    assert.ok(post, "应当调用删除整课接口");
    assert.deepEqual(post.body, {});
});

test("课程详情页可删整课并回到列表", async () => {
    const h = harness([
        {match: route => route.startsWith("/courses/capture-beginner/versions/"),
         reply: COURSE_PACKET},
        {match: route => route === "/courses", reply: {courses: []}},
        {match: route => route.endsWith("/delete"),
         reply: {deleted: true, course_id: "capture-beginner", versions: [1]}}
    ]);
    await h.context.openCourse("capture-beginner");
    const remove = h.get("course-delete");
    assert.equal(remove.textContent, "删除整课");
    h.context.location.hash = "#courses/capture-beginner";
    await remove.onclick();
    assert.equal(remove.textContent, "确认删除整课?");
    assert.ok(!h.calls.some(call => call.route.endsWith("/delete")));
    await remove.onclick();
    assert.ok(h.calls.some(call => call.route === "/courses/capture-beginner/delete"));
    assert.equal(h.context.location.hash, "#courses");
});

test("课程详情列出目录", async () => {
    const h = harness([
        {match: route => route.startsWith("/courses/capture-beginner/versions/"),
         reply: COURSE_PACKET}
    ]);
    await h.context.openCourse("capture-beginner");
    assert.equal(h.get("course-title").textContent, "吃子入门");
    assert.equal(h.get("course-outline").children.length, 2);
});

test("演示课标明作者来源并显式进入样例体验", async () => {
    const h = harness([
        {match: route => route === "/courses", reply: {courses: [{course_id: "sample", version: 1,
            title: "样例", status: "demo", slides: 8, lessons: 1,
            provenance: {source: "fixture", label: "开发演示样例", detail: "测试素材"}}]}},
        {match: route => route === "/enrollments", reply: ENROLL_PACKET}
    ]);
    await h.context.loadCourses();
    const card = h.get("courses-list").children[0];
    assert.ok(card.children.some(child => child.textContent.includes("开发演示样例")));
    assert.ok(!card.children[2].textContent.includes("已发布"));
    const button = card.children.at(-1).children.find(child => child.textContent === "体验样例");
    assert.ok(button);
    await button.onclick();
    assert.equal(h.calls.find(call => call.route === "/enrollments").body.allow_demo, true);
});

test("开始学习会建学习记录并跳到学习页", async () => {
    const h = harness([
        {match: route => route === "/enrollments", reply: ENROLL_PACKET}
    ]);
    await h.context.startCourse("capture-beginner");
    const post = h.calls.find(call => call.route === "/enrollments");
    assert.deepEqual(post.body, {course_id: "capture-beginner"});
    assert.ok(h.context.location.hash.startsWith("#learn/enr-1/"));
});

test("课程详情使用最新版并阻止未发布版本开课", async () => {
    const h = harness([{match: route => route.endsWith("/versions/2"),
        reply: {...COURSE_PACKET, version: 2, status: "needs_review"}}]);
    h.context.app.course.courses = [
        {course_id: "capture-beginner", version: 1},
        {course_id: "capture-beginner", version: 2}
    ];
    await h.context.openCourse("capture-beginner");
    assert.equal(h.context.app.course.version, 2);
    assert.equal(h.get("course-start").disabled, true);
    assert.equal(h.get("course-start").textContent, "尚未正式发布");
});

test("演示生成任务不能显示为正式发布", () => {
    const h = harness([]);
    h.context.renderGeneration({status: "succeeded", bundle_status: "demo",
        model_config: {model: "test:model", effort: "low"}, usage: {model_calls: 2, total_tokens: 100},
        cache_hit_rate: 0.75});
    assert.equal(h.get("gen-status").children[0].textContent, "演示样例已保存");
    assert.ok(h.get("gen-status").children.some(row => row.textContent.includes("test:model")));
    assert.ok(h.get("gen-status").children.some(row => row.textContent.includes("缓存命中 75%")));
});

test("学习页渲染页面、步骤与棋盘", async () => {
    const h = harness([
        {match: route => route.startsWith("/enrollments/"),
         reply: {enrollment: ENROLL_PACKET.enrollment, course: COURSE_PACKET,
             progress: {total_slides: 2, done_slides: 0, slides: []},
             outcome: {passed: false, missing: ["还差一道"], evidence: []},
             activities: [ENROLL_PACKET.activity]}},
        {match: route => route === "/coach/resolve",
         reply: {thread: {thread_id: "thread-1"}, context: {}, label: "capture-beginner · slide-01"}},
        {match: route => route.startsWith("/activities/"), reply: {created: true, event: {}, progress: {}}}
    ]);
    await h.context.loadEnrollment("enr-1", "slide-01");
    assert.equal(h.get("slide-title").textContent, "先认识气");
    assert.equal(h.get("slide-index").textContent, "1 / 2");
    // 任务条不能把副标题区的讲解原文再复读一遍。
    assert.notEqual(h.get("slide-task").textContent, h.get("slide-narration").textContent);
    assert.equal(h.get("slide-steps").children.length, 1);
    assert.equal(h.get("slide-prev").disabled, true);    // 第一页: 上一页禁用 (course.js 自带 enable)
    assert.equal(h.get("slide-next").disabled, false);   // 还有下一页
    assert.equal(h.get("learn-thumbs").children.length, 2);
    // 概念页棋盘也可点: 点到棋块应描边整块并标出气, 提交/作答区隐藏。
    assert.equal(vm.runInContext("courseBoard.playable", h.context), true);
    assert.equal(h.get("slide-submit").hidden, true);
    assert.equal(h.get("slide-answer").hidden, true);
    h.context.pickCourseCoord("D6");
    let marks = h.context.app.course.marks;
    assert.ok(marks.some(m => m.coord === "D6" && m.ring));
    assert.ok(marks.some(m => m.coord === "D5" && m.mark === "note"));
    h.context.pickCourseCoord("E5");                      // 点空点: 切换一个标记
    assert.ok(h.context.app.course.marks.some(m => m.coord === "E5"));
    h.get("slide-steps").children[0].onclick();           // 步骤行可点: 跳回第一步演示帧
    // 新模型: 演示标记在演示帧上 (Board markers), 学生在观察模式点的标记不混进演示帧,
    // 也不进教练上下文 (那是「指给教练看」模式的 pointedCoords 的职责)。
    const boardMarks = vm.runInContext("courseBoard.markers", h.context);
    assert.ok(boardMarks.some(m => m.coord === "D6" && m.ring));
    assert.ok(!boardMarks.some(m => m.coord === "E5"));
    assert.equal(vm.runInContext("coachPanel.context.step_index", h.context), 0);
    assert.equal(vm.runInContext("coachPanel.context.selected_coord", h.context), undefined);
    // 无棋盘页不渲染空棋盘区与模式条 (封面/回顾等纯文字页)。
    const firstSlide = h.context.app.course.course.lessons[0].slides[0];
    const savedRef = firstSlide.board_ref;
    firstSlide.board_ref = "";
    h.context.renderSlide();
    assert.equal(h.get("slide-board-stage").hidden, true);
    assert.equal(h.get("slide-modebar").hidden, true);
    firstSlide.board_ref = savedRef;
    h.context.renderSlide();
    assert.equal(h.get("slide-board-stage").hidden, false);
    h.context.app.course.slideId = "slide-06";            // 切页: 状态重置在 enterSlideState + 上下文 slide 同步
    h.context.enterSlideState();
    h.context.renderSlide();
    assert.equal(vm.runInContext("coachPanel.context.slide_id", h.context), "slide-06");
    assert.equal(h.context.app.course.marks.length, 0);
    assert.equal(h.get("learn-context-label").textContent, "capture-beginner · slide-01");
    assert.equal(vm.runInContext("coachPanel.thread.thread_id", h.context), "thread-1");
});

test("提交作答会发学习事件并显示反馈", async () => {
    const h = harness([
        {match: route => route.startsWith("/enrollments/"),
         reply: {enrollment: ENROLL_PACKET.enrollment, course: COURSE_PACKET,
             progress: {total_slides: 2, done_slides: 0, slides: []},
             outcome: {passed: false, missing: [], evidence: []},
             activities: [ENROLL_PACKET.activity]}},
        {match: route => route === "/coach/resolve",
         reply: {thread: {thread_id: "thread-1"}, context: {}, label: "吃子入门"}},
        {match: route => route.startsWith("/activities/"),
         reply: {created: true, event: {correct: true}, progress: {done_slides: 1, total_slides: 2},
             feedback: {correct: "对了, 这就是这一页要练的那一步。"}, hint: null}}
    ]);
    await h.context.loadEnrollment("enr-1", "slide-06");
    h.context.app.course.answer = "F3";
    await h.context.submitSlide();
    const post = h.calls.find(call => call.body && call.body.kind === "exercise_submitted");
    assert.ok(post, "应当发出一次 exercise_submitted");
    assert.equal(post.body.kind, "exercise_submitted");
    assert.equal(post.body.slide_id, "slide-06");
    // 新事件形状: 作答放在 response 里 (服务端 check_response 按此判定), 不再用扁平 answer。
    assert.equal(post.body.response.type, "coord");
    assert.equal(post.body.response.coord, "F3");
    assert.equal(h.get("slide-feedback").textContent, "对了, 这就是这一页要练的那一步。");
});

test("请求提示会拿到分级提示", async () => {
    const h = harness([
        {match: route => route.startsWith("/enrollments/"),
         reply: {enrollment: ENROLL_PACKET.enrollment, course: COURSE_PACKET,
             progress: {total_slides: 2, done_slides: 0, slides: []},
             outcome: {passed: false, missing: [], evidence: []},
             activities: [ENROLL_PACKET.activity]}},
        {match: route => route === "/coach/resolve",
         reply: {thread: {thread_id: "thread-1"}, context: {}, label: "吃子入门"}},
        {match: route => route.startsWith("/activities/"),
         reply: {created: true, event: {}, progress: {}, hint: {level: 1, hint: "先数它的气"}}}
    ]);
    await h.context.loadEnrollment("enr-1", "slide-06");
    await h.context.requestHint();
    assert.equal(h.get("slide-feedback").textContent, "提示 1：先数它的气");
    const post = h.calls.filter(call => call.route.startsWith("/activities/")).pop();
    assert.equal(post.body.kind, "hint_requested");
    // 级别由服务端 sequential 下发: 客户端上报当前已知级别 (首次 0), 不自报跳级。
    assert.equal(post.body.hint_level, 0);
    assert.equal(h.context.app.course.hintLevel, 1);
});

test("标气动作会把棋块与气点标到棋盘上", async () => {
    const h = harness([
        {match: route => route.startsWith("/enrollments/"),
         reply: {enrollment: ENROLL_PACKET.enrollment, course: COURSE_PACKET,
             progress: {total_slides: 2, done_slides: 0, slides: []},
             outcome: {passed: false, missing: [], evidence: []},
             activities: [ENROLL_PACKET.activity]}},
        {match: route => route === "/coach/resolve",
         reply: {thread: {thread_id: "thread-1"}, context: {}, label: "吃子入门"}},
        {match: route => route.startsWith("/activities/"), reply: {created: true, event: {}, progress: {}}}
    ]);
    await h.context.loadEnrollment("enr-1", "slide-01");
    await h.context.playStep(0);
    // 演示帧标记经 Board 呈现 (frame.marks), 不写学生 state.marks。
    const marks = vm.runInContext("courseBoard.markers", h.context);
    assert.equal(marks.length, 1);
    assert.equal(marks[0].coord, "D6");
    assert.ok(marks[0].ring);
});

test("教练发消息会先建运行再订阅事件", async () => {
    const h = harness([
        {match: route => route === "/coach/resolve",
         reply: {thread: {thread_id: "thread-1"}, context: {}, label: "吃子入门"}},
        {match: route => route === "/coach/runs",
         reply: {run_id: "run-1", thread_id: "thread-1", status: "queued"}}
    ]);
    h.context.app.overview = {model_config: {model: "go:muse", effort: "medium"}};
    const packet = await h.context.coachSend("为什么这里不能直接提?");
    assert.equal(packet.run_id, "run-1");
    const post = h.calls.find(call => call.route === "/coach/runs");
    assert.equal(post.body.message, "为什么这里不能直接提?");
    assert.equal(post.body.thread_id, "thread-1");
    assert.equal(post.body.model_config.model, "go:muse");
    assert.equal(post.body.model_config.effort, "medium");
    assert.equal(vm.runInContext("coachPanel.runId", h.context), "run-1");
});

test("教练会话恢复时会把历史问答与工具步骤渲染出来", async () => {
    const h = harness([
        {match: route => route === "/coach/resolve",
         reply: {thread: {thread_id: "thread-1"}, context: {}, label: "吃子入门"}},
        {match: route => route === "/coach/threads/thread-1",
         reply: {messages: [
             {role: "user", content: "这块黑棋有几口气？", run_id: null, tool_calls: []},
             {role: "assistant", content: "已绑定到这块黑棋，我来数一下。", run_id: "run-1",
              tool_calls: [{id: "c1", type: "function",
                            function: {name: "inspect_groups", arguments: "{}"}}]},
             {role: "assistant", content: "只有 1 口气，就是 B2。", run_id: "run-1",
              tool_calls: []}],
          runs: [{run_id: "run-1", usage: {input: 1000, output: 200, cache_hit_rate: 0.5}}]}}
    ]);
    h.context.coachBind("learn");
    await h.context.coachResolve({});
    const turns = h.get("learn-coach-thread").children;
    assert.equal(turns.length, 2);
    assert.equal(turns[0].children[0].textContent, "这块黑棋有几口气？");
    const steps = turns[1].children[0].children.map(el => el.textContent);
    assert.ok(steps.some(t => t.includes("已绑定到这块黑棋")));
    assert.ok(steps.some(t => t.includes("工具 inspect_groups 完成")));
    assert.ok(steps.some(t => t.includes("缓存命中 50%")));
    assert.equal(turns[1].children[1].textContent, "只有 1 口气，就是 B2。");
});

test("历史回放按轮重建思维链折叠块, 加密说明淡化显示", async () => {
    const h = harness([
        {match: route => route === "/coach/threads/thread-1",
         reply: {messages: [
             {role: "user", content: "这手该补哪?", run_id: null, tool_calls: []},
             {role: "assistant", content: "补在 C3。", run_id: "run-1", tool_calls: []},
             {role: "assistant", content: "再看这手。", run_id: "run-2", tool_calls: []}],
          runs: [
              {run_id: "run-1", reasoning: [
                  {text: "先数气。", note: false},
                  {text: "（该模型仅返回加密推理项，推理原文不可见）", note: true}]},
              {run_id: "run-2", reasoning: []}]}}
    ]);
    h.context.coachBind("learn");
    await h.context.coachLoadHistory("thread-1");
    const turns = h.get("learn-coach-thread").children
        .filter(el => String(el.className).includes("coach-turn"));
    const boxes = turns[1].children[0].children
        .filter(el => String(el.className).includes("coach-thoughts"));
    assert.equal(boxes.length, 1, "每轮只应有一个思维链折叠块");
    assert.equal(boxes[0].children[0].textContent, "使用了 2 个 思考");
    assert.equal(boxes[0].children[1].textContent, "先数气。");
    assert.ok(String(boxes[0].children[2].className).includes("muted"),
        "加密推理说明应当淡化显示");
    const second = turns[2].children[0].children
        .filter(el => String(el.className).includes("coach-thoughts"));
    assert.equal(second.length, 0, "没有思考的轮次不显示思维链块");
});

test("教练流式事件分开展示思考、工具步骤与最终回答", async () => {
    const h = harness([
        {match: route => route === "/coach/resolve",
         reply: {thread: {thread_id: "thread-1"}, context: {}, label: "吃子入门"}},
        {match: route => route === "/coach/threads/thread-1", reply: {messages: [], runs: []}},
        {match: route => route === "/coach/runs",
         reply: {run_id: "run-1", thread_id: "thread-1", status: "queued"}}
    ]);
    h.context.app.overview = {model_config: {model: "go:muse", effort: "medium"}};
    h.context.coachBind("learn");
    await h.context.coachResolve({});
    await h.context.coachSend("为什么这里不能直接提?");
    const source = vm.runInContext("coachPanel.stream", h.context);
    assert.ok(source, "应当订阅事件流");
    const fire = (type, seq, payload) =>
        source.listeners[type]({type, data: JSON.stringify({seq, type, payload})});
    fire("run.started", 1, {});
    fire("reasoning.delta", 2, {content: "先看气数。"});
    fire("model.delta", 3, {content: "我先读盘数气。"});
    fire("model.completed", 35, {input: 100, output: 20, cached_input: 75});
    fire("tool.started", 4, {tool: "inspect_groups", operation_id: "op-1"});
    fire("tool.completed", 5, {tool: "inspect_groups", operation_id: "op-1"});
    fire("model.delta", 6, {content: "只有一口气 B2。"});
    fire("run.finished", 7, {status: "succeeded",
        usage: {input: 100, output: 20, cache_hit_rate: 0.75}});
    const turns = h.get("learn-coach-thread").children
        .filter(el => String(el.className).includes("coach-turn"));
    assert.equal(turns[0].children[0].textContent, "为什么这里不能直接提?");
    const stepEls = turns[1].children[0].children;
    const steps = stepEls.map(el => el.textContent);
    // 思维链收在一个可折叠块里: 标题按段计数, 展开才是推理原文。
    const thoughts = stepEls.find(el => String(el.className).includes("coach-thoughts"));
    assert.ok(thoughts, "应当有思维链折叠块");
    assert.equal(thoughts.children[0].textContent, "使用了 1 个 思考");
    assert.equal(thoughts.children[1].textContent, "先看气数。");
    assert.ok(steps.some(t => t.includes("我先读盘数气。")));
    assert.ok(steps.some(t => t.includes("工具 inspect_groups 完成")));
    assert.ok(steps.some(t => t.includes("模型调用 · 输入 100 · 缓存 75")));
    assert.ok(steps.some(t => t.includes("缓存命中 75%")));
    // 中间旁白进了步骤, 最终气泡只留结论, 不和用户问题黏在一起。
    assert.equal(turns[1].children[1].textContent, "只有一口气 B2。");
    assert.equal(vm.runInContext("coachPanel.sending", h.context), false);
});

test("生成课程会发任务并把结果渲染出来", async () => {
    const h = harness([
        {match: route => route === "/courses/generations",
         reply: {run_id: "gen-1", course_id: "capture-drill", status: "queued"}},
        {match: route => route.startsWith("/courses/generations/"),
         reply: {generation: {run_id: "gen-1", status: "succeeded", course_id: "capture-drill",
             version: 1, bundle_status: "ready", stages_done: ["spec", "outline", "publish"],
             issues: []}}},
        {match: route => route === "/courses",
         reply: {courses: [{course_id: "capture-drill", version: 1, title: "吃子入门",
             goal: "学会找最后一口气", status: "ready", slides: 8, lessons: 1}]}}
    ]);
    h.get("gen-title").value = "吃子入门";
    h.get("gen-goal").value = "学会找到棋块的最后一口气";
    h.get("gen-concepts").value = "liberties, capture";
    h.context.app.overview = {model_config: {model: "go:muse-ember", effort: "max"}};
    await h.context.startGeneration();
    const post = h.calls.find(call => call.route === "/courses/generations");
    assert.ok(post, "应当发出一次生成请求");
    assert.equal(post.body.title, "吃子入门");
    assert.deepEqual(post.body.concept_ids, ["liberties", "capture"]);
    assert.deepEqual(post.body.model_config, {model: "go:muse-ember", effort: "max"});
    assert.ok(post.body.request_id, "应当带 request_id");
    const status = h.get("gen-status");
    assert.equal(status.children[0].textContent, "已发布");
    assert.equal(status.children[1].textContent, "课程 capture-drill · v1");
});

test("生成状态渲染有序阶段条与事件时间线", () => {
    const h = harness([]);
    h.context.renderGeneration({
        status: "running", course_id: "some-drill",
        model_config: {model: "go:muse", effort: "high"},
        usage: {model_calls: 3, total_tokens: 9000}, cache_hit_rate: 0.42,
        stage_progress: [
            {stage: "spec", label: "目标解析", state: "done", detail: ""},
            {stage: "outline", label: "大纲", state: "done", detail: ""},
            {stage: "materials", label: "素材", state: "running", detail: ""},
            {stage: "verification", label: "棋理验证", state: "pending", detail: ""}],
        timeline: [
            {seq: 1, type: "stage.started", text: "开始：目标解析"},
            {seq: 2, type: "stage.completed", text: "完成：目标解析"},
            {seq: 3, type: "model.completed", text: "模型调用 · 输入 800 · 缓存 600 · 共 1200 tokens"}],
        issues: []});
    const status = h.get("gen-status");
    const bar = status.children.find(row => row.className.includes("gen-stages"));
    assert.ok(bar, "应当渲染阶段条");
    assert.deepEqual(bar.children.map(chip => chip.textContent),
        ["✓ 目标解析", "✓ 大纲", "▶ 素材", "○ 棋理验证"]);
    const timeline = status.children.find(row => row.className.includes("gen-timeline"));
    assert.ok(timeline, "应当渲染事件时间线");
    assert.deepEqual(timeline.children.map(li => li.textContent),
        ["开始：目标解析", "完成：目标解析",
         "模型调用 · 输入 800 · 缓存 600 · 共 1200 tokens"]);
});

test("服务重启中断的生成显示恢复执行按钮并续跑轮询", async () => {
    const h = harness([
        {match: route => route === "/coach/runs/run-old/resume",
         reply: {task_id: "atask-1", run_id: "run-new", parent_run_id: "run-old",
             status: "queued", resumed: true}},
        {match: route => route.startsWith("/courses/generations/"),
         reply: {generation: {run_id: "run-new", status: "succeeded", bundle_status: "ready",
             course_id: "capture-drill", version: 1, issues: []}}},
        {match: route => route === "/courses",
         reply: {courses: [{course_id: "capture-drill", version: 1, title: "吃子入门",
             goal: "学会找最后一口气", status: "ready", slides: 8, lessons: 1}]}}
    ]);
    const findResume = () => h.get("gen-status").children
        .flatMap(row => row.children || [])
        .find(el => el.textContent === "恢复执行");
    // 正常运行中不显示恢复按钮。
    h.context.renderGeneration({status: "running", task_status: "running",
        run_id: "run-old", issues: []});
    assert.equal(findResume(), undefined);
    // 服务重启中断: task_status=partial (聚合 status 仍是 running) 时显示按钮。
    h.context.renderGeneration({
        status: "running", task_status: "partial",
        run_id: "run-old", current_run_id: "run-old", agent_task_id: "atask-1",
        executor_version: "agent-v2",
        error: "服务重启中断, 草稿与进度已保留, 可恢复执行", issues: []});
    assert.equal(h.get("gen-status").children[0].textContent,
        "已中断，草稿与进度已保留，可恢复执行或取消");
    const button = findResume();
    assert.ok(button, "partial 时应当渲染恢复执行按钮");
    assert.ok(h.get("gen-status").children.flatMap(row => row.children || [])
        .some(el => el.textContent === "取消生成"), "partial 时应当同时给出取消入口");
    await button.onclick();
    assert.ok(h.calls.some(call => call.route === "/coach/runs/run-old/resume"),
        "应当调用续跑接口");
    assert.ok(h.calls.some(call => call.route === "/courses/generations/run-new"),
        "恢复后应当按新 run 继续轮询");
    assert.equal(h.get("gen-status").children[0].textContent, "已发布");
    assert.equal(findResume(), undefined);
});

test("刷新后恢复未完成生成的面板并显示恢复执行按钮", async () => {
    const h = harness([
        {match: route => route.startsWith("/coach/tasks"),
         reply: route => route.includes("status=partial")
            ? {tasks: [{task_id: "atask-1", status: "partial", intent: "author_course",
                        current_run_id: "run-old", created_at: "2026-12-14 09:59:42",
                        updated_at: new Date().toISOString()},
                       {task_id: "atask-9", status: "partial", intent: "author_course",
                        current_run_id: "run-stale", created_at: "2026-12-14 10:00:00",
                        updated_at: "2026-12-11T22:40:21"},
                       {task_id: "atask-0", status: "partial", intent: "author_course",
                        current_run_id: "run-ancient", created_at: "2026-12-11 22:40:21",
                        updated_at: "2026-12-11T22:40:21"}]}
            : {tasks: []}},
        {match: route => route.startsWith("/courses/generations/"),
         reply: {generation: {run_id: "run-old", status: "partial", task_status: "partial",
             agent_task_id: "atask-1", current_run_id: "run-old",
             error: "服务重启中断, 草稿与进度已保留, 可恢复执行", issues: []}}}
    ]);
    await h.context.restoreGeneration();
    assert.ok(!h.calls.some(call => call.route.includes("status=failed")),
        "不应去翻已失败的历史记录");
    assert.ok(h.calls.some(call => call.route === "/courses/generations/run-old"),
        "应当按最近一条中断任务的 run 恢复轮询");
    const button = h.get("gen-status").children
        .flatMap(row => row.children || [])
        .find(el => el.textContent === "恢复执行");
    assert.ok(button, "恢复出的面板应当带恢复执行按钮");
});

test("生成中显示取消按钮, 取消后停在已取消且操作入口消失", async () => {
    const h = harness([
        {match: route => route === "/coach/runs/run-1/cancel",
         reply: {run: {run_id: "run-1", status: "cancelled"}}},
        {match: route => route.startsWith("/courses/generations/"),
         reply: {generation: {run_id: "run-1", status: "cancelled", task_status: "cancelled",
             agent_task_id: "atask-1", current_run_id: "run-1", issues: []}}}
    ]);
    const findButton = label => h.get("gen-status").children
        .flatMap(row => row.children || []).find(el => el.textContent === label);
    h.context.renderGeneration({status: "running", task_status: "running",
        run_id: "run-1", current_run_id: "run-1", agent_task_id: "atask-1", issues: []});
    assert.equal(findButton("恢复执行"), undefined);
    const cancel = findButton("取消生成");
    assert.ok(cancel, "正在生成时应当有取消入口");
    await cancel.onclick();
    assert.ok(h.calls.some(call => call.route === "/coach/runs/run-1/cancel"),
        "应当调用取消接口");
    assert.equal(h.get("gen-status").children[0].textContent, "已取消");
    assert.equal(findButton("取消生成"), undefined);
    assert.equal(findButton("恢复执行"), undefined);
});

test("生成轮询遇到瞬时请求失败会重试而不是死停在旧状态", async () => {
    let attempts = 0;
    const h = harness([
        {match: route => route.startsWith("/courses/generations/"),
         reply: () => {
             attempts += 1;
             if (attempts < 3) throw new Error("connection reset");
             return {generation: {run_id: "run-1", status: "succeeded",
                 bundle_status: "ready", course_id: "capture-drill", version: 1, issues: []}};
         }},
        {match: route => route === "/courses",
         reply: {courses: [{course_id: "capture-drill", version: 1, title: "吃子入门",
             goal: "g", status: "ready", slides: 8, lessons: 1}]}}
    ]);
    const out = await h.context.pollGeneration("run-1");
    assert.equal(out.status, "succeeded");
    assert.equal(h.get("gen-status").children[0].textContent, "已发布");
});

test("审查中的课程只显示问题清单, 不给开始学习", async () => {
    const h = harness([
        {match: route => route === "/courses",
         reply: {courses: [{course_id: "capture-draft", version: 1, title: "草稿课",
             goal: "还在审查", status: "needs_review", slides: 6, lessons: 1}]}}
    ]);
    await h.context.loadCourses();
    const card = h.get("courses-list").children[0];
    const labels = card.children.flatMap(item => (item.children || []).map(child => child.textContent));
    assert.ok(labels.includes("还在审查, 暂不能学习"));
    assert.ok(!labels.includes("开始学习"));
});

test("来源待核实的课程在卡片上直说原因", async () => {
    const h = harness([
        {match: route => route === "/courses",
         reply: {courses: [{course_id: "legacy-drill", version: 1, title: "来历不明的课",
             goal: "验证通过但没有内置 Coach 生成记录", status: "needs_review",
             slides: 6, lessons: 1,
             provenance: {source: "legacy-unverified", label: "历史课程 · 来源待核实",
                 detail: "缺少可核对的模型与生成任务记录，暂不作为正式课程发布。"}}]}}
    ]);
    await h.context.loadCourses();
    const card = h.get("courses-list").children[0];
    const texts = card.children.flatMap(item => item.children && item.children.length
        ? item.children.map(child => child.textContent) : [item.textContent]);
    assert.ok(texts.some(t => t.includes("来源待核实, 暂不能学习")));
    assert.ok(card.children[2].textContent.includes("来源待核实"));
    assert.ok(!card.children[2].textContent.includes("待审查"));
});

test("同一课程的每个版本各列一张卡并按生成时间排序", async () => {
    const h = harness([
        {match: route => route === "/courses",
         reply: {courses: [
            {course_id: "capture-beginner", version: 2, title: "吃子入门", goal: "新版",
             status: "ready", slides: 8, lessons: 1, created_at: "2026-12-14 11:22:53"},
            {course_id: "capture-beginner", version: 1, title: "吃子入门 v1", goal: "旧版",
             status: "ready", slides: 8, lessons: 1, created_at: "2026-12-12 23:20:10"}]}},
        {match: route => route === "/enrollments",
         reply: {enrollment: {enrollment_id: "enr-1"}, activity: {payload: {slide_id: "slide-01"}}}}
    ]);
    await h.context.loadCourses();
    const cards = h.get("courses-list").children;
    assert.equal(cards.length, 2);
    // 按时间从旧到新: 第一张是 12-12 的旧版 (不消失), 第二张是新版。
    assert.ok(cards[0].children.some(el =>
        (el.textContent || "").includes("生成时间：2026-12-12 23:20")));
    assert.ok(cards[1].children.some(el =>
        (el.textContent || "").includes("生成时间：2026-12-14 11:22")));
    // 点旧版卡的报名要带上旧版版本号, 不能被最新版顶掉。
    const learn = cards[0].children.flatMap(item => item.children || [])
        .find(el => el.textContent === "开始学习");
    assert.ok(learn, "旧版卡应当有开始学习");
    h.context.location.hash = "#courses"; // startCourse 会改 hash, 免得影响后续断言
    await learn.onclick();
    const post = h.calls.find(call => call.route === "/enrollments");
    assert.ok(post && post.body.course_version === 1,
        "旧版卡报名应当提交 course_version=1");
});

test("ai.js 的 highestEffort 按强度序取最高 (内置 agent 默认)", () => {
    // ai.js 是整页脚本不便整体加载: 只抽出强度序与助手函数验证纯逻辑。
    const source = fs.readFileSync(path.join(WEB, "ai.js"), "utf8");
    const start = source.indexOf("const effortOrder");
    const end = source.indexOf("\n}", start);   // 文件是 CRLF, 不能按 "\n}\n" 找
    assert.ok(start >= 0 && end > start, "应当找到 effortOrder/highestEffort");
    const highestEffort = vm.runInNewContext(
        source.slice(start, end + 2) + "\nhighestEffort;");
    assert.equal(highestEffort(["max", "low", "xhigh"]), "max");
    assert.equal(highestEffort(["xhigh", "low"]), "xhigh");
    assert.equal(highestEffort(["none", "high"]), "high");
    assert.equal(highestEffort(["none"]), "none");
    assert.equal(highestEffort(undefined), "max");
});

/* ---------------------------------------------------- 生成任务状态与恢复 */

function generationButtons(h, label) {
    return h.get("gen-status").children
        .flatMap(row => row.children || [])
        .filter(el => el.textContent === label);
}

function generationHead(h) {
    return h.get("gen-status").children[0].textContent;
}

test("生成轮询遇到 partial 快照但已有新 Run 时继续跟到终态", async () => {
    const clock = fakeClock();
    const replies = [deferred(), deferred(), deferred()];
    let polled = 0;
    const h = harness([
        {match: route => route.startsWith("/courses/generations/"),
         reply: () => replies[polled++].promise},
        {match: route => route === "/courses", reply: {courses: []}}
    ], {timers: clock});
    let finished = false;
    const loop = h.context.pollGeneration("run-1");
    loop.then(() => { finished = true; }, () => { finished = true; });
    await settle();
    assert.equal(polled, 1, "应当只发出第一次轮询");
    // 首个 Run 的 partial 不应早退: current_run_id 已指向续跑的 run-2。
    replies[0].resolve({generation: {run_id: "run-1", status: "running",
        task_status: "partial", agent_task_id: "atask-1",
        current_run_id: "run-2", issues: []}});
    await settle();
    assert.equal(finished, false, "partial 快照后有新 Run, 不能提前返回");
    assert.ok(generationHead(h).includes("已中断"));
    await clock.advance(1000);
    assert.equal(polled, 2, "应当继续轮询到下一个状态");
    replies[1].resolve({generation: {run_id: "run-1", status: "running",
        task_status: "running", agent_task_id: "atask-1",
        current_run_id: "run-2", issues: []}});
    await settle();
    assert.equal(finished, false);
    assert.equal(generationHead(h), "正在生成");
    await clock.advance(1000);
    replies[2].resolve({generation: {run_id: "run-1", status: "succeeded",
        task_status: "succeeded", agent_task_id: "atask-1",
        current_run_id: "run-2", bundle_status: "ready",
        course_id: "capture-drill", version: 1, issues: []}});
    const out = await loop;
    assert.equal(out.status, "succeeded");
    assert.equal(finished, true);
    assert.equal(generationHead(h), "已发布");
    assert.equal(polled, 3);
    assert.equal(h.context.app.course.pollPromise, null);
    assert.equal(clock.pending(), 0, "终态后不应留下轮询定时器");
});

test("取消后的迟到运行响应不能把面板改回正在生成", async () => {
    const clock = fakeClock();
    const late = deferred();
    const h = harness([
        {match: route => route.startsWith("/courses/generations/"),
         reply: () => late.promise},
        {match: route => route === "/coach/runs/run-1/cancel",
         reply: {run: {run_id: "run-1", status: "cancelled"}}}
    ], {timers: clock});
    h.context.renderGeneration({status: "running", task_status: "running",
        run_id: "run-1", current_run_id: "run-1", agent_task_id: "atask-1", issues: []});
    const loop = h.context.pollGeneration("run-1");
    await settle();
    const cancel = generationButtons(h, "取消生成")[0];
    assert.ok(cancel, "运行中应当有取消入口");
    await cancel.onclick();
    assert.equal(cancel.disabled, true, "取消按钮应保持禁用直到终态面板替换它");
    assert.equal(generationHead(h), "已取消");
    assert.equal(generationButtons(h, "取消生成").length, 0);
    assert.equal(generationButtons(h, "恢复执行").length, 0);
    // 取消没有另起轮询: 仍只有取消前那次在途请求。
    assert.equal(h.calls.filter(call =>
        call.route.startsWith("/courses/generations/")).length, 1);
    // 取消前发出的迟到响应: 不能重绘“正在生成”或重新给出可用取消按钮。
    late.resolve({generation: {run_id: "run-1", status: "running",
        task_status: "running", current_run_id: "run-1",
        agent_task_id: "atask-1", issues: []}});
    await loop;
    await settle();
    assert.equal(generationHead(h), "已取消");
    assert.ok(!h.get("gen-status").children.some(row =>
        row.textContent.includes("正在生成")));
    assert.equal(generationButtons(h, "取消生成").length, 0);
    assert.equal(clock.pending(), 0, "取消后不应留下轮询定时器");
});

test("取消等待期间轮询重绘也不能重新启用取消按钮", async () => {
    const clock = fakeClock();
    const pollReply = deferred();
    const cancelReply = deferred();
    const h = harness([
        {match: route => route.startsWith("/courses/generations/"),
         reply: () => pollReply.promise},
        {match: route => route === "/coach/runs/run-1/cancel",
         reply: () => cancelReply.promise}
    ], {timers: clock});
    h.context.renderGeneration({status: "running", task_status: "running",
        run_id: "run-1", current_run_id: "run-1", agent_task_id: "atask-1", issues: []});
    const loop = h.context.pollGeneration("run-1");
    await settle();
    const cancel = generationButtons(h, "取消生成")[0];
    const cancelling = cancel.onclick();
    await settle();
    assert.equal(cancel.disabled, true, "取消请求未完成时按钮应禁用");
    // 取消还没返回, 轮询先回来一条运行中状态: 重绘出的取消按钮也必须禁用。
    pollReply.resolve({generation: {run_id: "run-1", status: "running",
        task_status: "running", current_run_id: "run-1",
        agent_task_id: "atask-1", issues: []}});
    await settle();
    const redrawn = generationButtons(h, "取消生成");
    assert.equal(redrawn.length, 1);
    assert.equal(redrawn[0].disabled, true, "取消等待期间不能重新给出可用取消按钮");
    cancelReply.resolve({run: {run_id: "run-1", status: "cancelled"}});
    await cancelling;
    assert.equal(generationHead(h), "已取消");
    await clock.advance(1000);
    await loop;
    assert.equal(generationButtons(h, "取消生成").length, 0);
    assert.equal(clock.pending(), 0);
});

test("同一 Run 的轮询可重入, 取消不会开第二条循环", async () => {
    const clock = fakeClock();
    const first = deferred();
    let polls = 0;
    const h = harness([
        {match: route => route.startsWith("/courses/generations/"),
         reply: () => { polls += 1; return first.promise; }},
        {match: route => route === "/coach/runs/run-1/cancel",
         reply: {run: {run_id: "run-1", status: "cancelled"}}}
    ], {timers: clock});
    h.context.renderGeneration({status: "running", task_status: "running",
        run_id: "run-1", current_run_id: "run-1", agent_task_id: "atask-1", issues: []});
    const loop = h.context.pollGeneration("run-1");
    const again = h.context.pollGeneration("run-1");
    assert.equal(again, loop, "同一 Run 应复用同一条轮询 Promise");
    await settle();
    assert.equal(polls, 1);
    const cancel = generationButtons(h, "取消生成")[0];
    await cancel.onclick();
    assert.equal(polls, 1, "取消不应为同一 Run 再发起轮询请求");
    assert.equal(h.context.app.course.pollPromise, null);
    assert.equal(h.calls.filter(call => call.route === "/coach/runs/run-1/cancel").length, 1);
    first.resolve({generation: {run_id: "run-1", status: "running",
        task_status: "running", current_run_id: "run-1",
        agent_task_id: "atask-1", issues: []}});
    await loop;
    assert.equal(polls, 1);
    assert.equal(generationHead(h), "已取消");
    assert.equal(clock.pending(), 0);
});

test("needs_review 渲染待处理与唯一的恢复/取消操作组", () => {
    const h = harness([]);
    h.context.renderGeneration({status: "running", task_status: "needs_review",
        run_id: "run-review", current_run_id: "run-review",
        agent_task_id: "atask-review", issues: []});
    assert.ok(generationHead(h).includes("待处理"));
    assert.ok(!generationHead(h).includes("正在生成"));
    const actions = h.get("gen-status").children
        .filter(row => String(row.className).includes("actions"));
    assert.equal(actions.length, 1, "只应有一组操作入口");
    assert.deepEqual(actions[0].children.map(el => el.textContent),
        ["恢复执行", "取消生成"]);
    assert.ok(String(actions[0].children[0].className).includes("primary"));
    assert.ok(!String(actions[0].children[1].className).includes("primary"));
    const statusRow = h.get("gen-status").children
        .find(row => row.textContent.startsWith("任务状态:"));
    assert.ok(statusRow, "应当有任务状态行");
    assert.ok(statusRow.textContent.includes("待处理"));
    assert.ok(!statusRow.textContent.includes("needs_review"));
});

test("failed/cancelled 任务状态不被聚合 running 误标为正在生成", () => {
    const failed = harness([]);
    failed.context.renderGeneration({status: "running", task_status: "failed",
        run_id: "run-a1", current_run_id: "run-a1",
        agent_task_id: "atask-a1", issues: []});
    assert.ok(generationHead(failed).includes("未完成"));
    assert.ok(!generationHead(failed).includes("正在生成"));
    const failedRow = failed.get("gen-status").children
        .find(row => row.textContent.startsWith("任务状态:"));
    assert.ok(failedRow && failedRow.textContent.includes("未完成"));
    assert.ok(!failedRow.textContent.includes("failed"));

    const cancelled = harness([]);
    cancelled.context.renderGeneration({status: "running", task_status: "cancelled",
        run_id: "run-c1", current_run_id: "run-c1",
        agent_task_id: "atask-c1", issues: []});
    assert.equal(generationHead(cancelled), "已取消");
    assert.equal(generationButtons(cancelled, "取消生成").length, 0);
    assert.equal(generationButtons(cancelled, "恢复执行").length, 0);
});

test("刷新恢复优先 running 任务而不是更新的 partial", async () => {
    const now = new Date().toISOString();
    const h = harness([
        {match: route => route === "/coach/tasks?status=running",
         reply: {tasks: [{task_id: "task-running", status: "running",
             intent: "author_course", current_run_id: "run-running",
             created_at: "2026-12-14 08:00:00", updated_at: now}]}},
        {match: route => route === "/coach/tasks?status=partial",
         reply: {tasks: [{task_id: "task-partial", status: "partial",
             intent: "author_course", current_run_id: "run-partial",
             created_at: "2026-12-14 10:00:00", updated_at: now}]}},
        {match: route => route.startsWith("/courses/generations/"),
         reply: {generation: {run_id: "run-running", status: "partial",
             task_status: "partial", agent_task_id: "task-running",
             current_run_id: "run-running", issues: []}}}
    ]);
    await h.context.restoreGeneration();
    assert.ok(h.calls.some(call => call.route === "/courses/generations/run-running"));
    assert.ok(!h.calls.some(call => call.route === "/courses/generations/run-partial"),
        "更新的 partial 不能盖过仍在运行的旧任务");
});

test("刷新恢复包含 revise_course 修订任务", async () => {
    const now = new Date().toISOString();
    const h = harness([
        {match: route => route.includes("status=partial"),
         reply: {tasks: [{task_id: "task-revise", status: "partial",
             intent: "revise_course", current_run_id: "run-revise",
             created_at: "2026-12-14 09:00:00", updated_at: now}]}},
        {match: route => route.startsWith("/courses/generations/"),
         reply: {generation: {run_id: "run-revise", status: "partial",
             task_status: "partial", agent_task_id: "task-revise",
             current_run_id: "run-revise", issues: []}}}
    ]);
    await h.context.restoreGeneration();
    assert.ok(h.calls.some(call => call.route === "/courses/generations/run-revise"),
        "修订任务也应当恢复生成面板");
});

/* --------------------------------------------------------- ai.js 状态文案 */

test("ai.js wsTaskStatusText 为等待/中断/待处理/失败给出可见标签", () => {
    const source = fs.readFileSync(path.join(WEB, "ai.js"), "utf8");
    const start = source.indexOf("const WS_TASK_STATUS_LABELS");
    const fnStart = source.indexOf("function wsTaskStatusText", start);
    const end = source.indexOf("\n}", fnStart);   // 文件是 CRLF
    assert.ok(start >= 0 && fnStart > start && end > fnStart,
        "应当找到 WS_TASK_STATUS_LABELS/wsTaskStatusText");
    const wsTaskStatusText = vm.runInNewContext(
        source.slice(start, end + 2) + "\nwsTaskStatusText;");
    assert.equal(wsTaskStatusText({has_active_task: true, task_status: "waiting_task"}),
        "等待子任务");
    assert.equal(wsTaskStatusText({has_active_task: false, task_status: "waiting_task"}), "");
    assert.equal(wsTaskStatusText({has_active_task: true, task_status: "waiting_user"}),
        "等补充");
    assert.equal(wsTaskStatusText({has_active_task: false, task_status: "partial"}),
        "已中断，可继续");
    assert.equal(wsTaskStatusText({has_active_task: false, task_status: "needs_review"}),
        "待处理");
    assert.equal(wsTaskStatusText({has_active_task: false, task_status: "failed"}),
        "未完成");
    assert.equal(wsTaskStatusText({has_active_task: false, task_status: "running"}), "");
    assert.equal(wsTaskStatusText({has_active_task: true, task_status: "queued"}), "已排队");
    assert.equal(wsTaskStatusText({has_active_task: true, task_status: "running"}), "进行中");
});

test("查看任务时切到 task.thread_id 指向的会话再跟随", async () => {
    const source = fs.readFileSync(path.join(WEB, "ai.js"), "utf8");
    const start = source.indexOf("async function wsOpenTask");
    const end = source.indexOf("\n}", start);   // 文件是 CRLF
    assert.ok(start >= 0 && end > start, "应当找到 wsOpenTask");
    const panel = {thread: {thread_id: "thr-current"}, sessionKey: "thr-current", taskId: ""};
    const opened = [];
    const context = {
        coachPanel: panel,
        location: {hash: "#coach"},
        watched: 0,
        notice() {},
        coachWatchTask() { context.watched += 1; },
        coachRefreshTaskCard: async () => ({}),
        coachOpenThread: async threadId => {
            opened.push(threadId);
            panel.thread = {thread_id: threadId};
            panel.sessionKey = threadId;
        }
    };
    const wsOpenTask = vm.runInNewContext(
        source.slice(start, end + 2) + "\nwsOpenTask;", context);
    await wsOpenTask({task_id: "task-2", thread_id: "thr-task"});
    assert.deepEqual(opened, ["thr-task"], "应当打开任务所属会话");
    assert.equal(context.location.hash, "#coach/thread/thr-task");
    assert.equal(panel.taskId, "task-2");
    assert.equal(context.watched, 1);
    // 已在同一会话: 不再重复打开, 只把任务卡切到新任务。
    await wsOpenTask({task_id: "task-3", thread_id: "thr-task"});
    assert.deepEqual(opened, ["thr-task"]);
    assert.equal(panel.taskId, "task-3");
    assert.equal(context.watched, 2);
});
