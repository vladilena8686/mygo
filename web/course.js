/* 交互式课件播放器 (§8、§15): 页面渲染、棋盘动作与学习事件。
 *
 * 路由: #courses 列表, #courses/{id} 课程详情, #learn/{enrollment}/{slide} 学习页。
 * 学习页把课件、棋盘、学生操作区和教练侧栏放在一起 (§8 的版式)。
 */

// app 由 ai.js 定义, 这里只挂课程这一块状态。
app.course = {courses: [], course: null, version: 0, enrollment: null,
    progress: null, outcome: null, slideId: "", step: 0, board: null,
    marks: [], answer: "", hintLevel: 0, request: 0, activityId: "",
    generation: null, generationTerminal: null, generationCancelPending: false,
    pollRunId: "", pollSeq: 0,
    pollPromise: null, mode: "observe", selectedPoints: [], pointedCoords: [],
    countAnswer: "", choiceAnswer: "", attemptId: "", demoFrame: -1,
    demoPlaying: false, demoSpeed: 1, demoTimer: null, viewedSlides: {}};

let courseBoard = null;
let lastRenderedSlideId = "";

// ai.js 的 enable 是 syncButtons 内的局部量, 本文件够不着: 这里自带同一语义的 helper,
// 否则 renderSlide 在画棋盘前抛 ReferenceError (棋盘空白、页面报错条)。
function enable(id, active) {
    const el = $(id);
    if (el && !el.hasAttribute("aria-busy")) el.disabled = !active;
}

function courseState() {
    return app.course;
}

function courseSlides() {
    const state = courseState();
    const lessons = (state.course && state.course.lessons) || [];
    const out = [];
    for (const lesson of lessons) {
        for (const slide of lesson.slides || []) out.push({...slide, lesson_id: lesson.lesson_id});
    }
    return out;
}

function courseSlide(slideId) {
    return courseSlides().find(slide => slide.slide_id === slideId) || null;
}

function courseMaterial(slide) {
    const state = courseState();
    if (!slide || !state.course) return null;
    // 每页 board 是服务端按页类型过滤过的视图 (作答页不含判定信息); 全局
    // materials 只作兜底 (旧课程/无 board 页)。
    if (slide.board) return slide.board;
    return (state.course.materials || {})[slide.board_ref] || null;
}

function slideInteraction(slide) {
    return (slide && slide.interaction) || {};
}

function slideKind(slide) {
    return slideInteraction(slide).kind || "";
}

/* 学生可见的步骤标签: 只说学习动作, 不暴露内部动作名/target_ref (UX-01)。 */
const STEP_LABELS = {
    highlight_group: "看清目标棋块", mark_liberties: "数一数它的气",
    play_variation: "看一遍这步变化", show_annotation: "听一段讲解",
    seek_position: "看这个局面", ask_question: "想一想, 有问题可以问教练",
    show_hint: "看个提示", assign_exercise: "自己试一试", navigate_slide: "继续往下学",
};

function stepLabel(step) {
    if (!step) return "";
    return step.text || STEP_LABELS[step.action] || "看这一步";
}

function defaultTaskText(slide) {
    const interaction = slideInteraction(slide);
    if (interaction.prompt) return interaction.prompt;
    const kind = interaction.kind;
    if (kind === "mark_points") return "在棋盘上点选所有符合要求的空点, 可以多选, 选好后核对。";
    if (kind === "single_move") return "请选择这一步的落点, 然后提交核对。";
    if (kind === "count_prediction") return "先判断数量, 填好后提交核对。";
    if (kind === "choice_prediction") return "请选择一个选项, 然后提交核对。";
    if (kind === "step_demo") return "跟着下面的步骤看这一步的变化, 可以逐步回看。";
    if (slide.type === "comparison") return "比较两个局面的差别, 注意棋子与气的变化。";
    // 任务条不要复读已在副标题区显示的讲解原文: 按页型给一句通用任务。
    if (slide.type === "concept") return "先看棋盘, 找到要观察的棋块和它的气。";
    if (slide.type === "demonstration") return "跟着下面的步骤看这一步的变化, 可以逐步回看。";
    if (slide.type === "recap") return "回顾本页的判断条件, 再继续往下学。";
    return "";
}

/* ------------------------------------------------------------ 课程列表 */

async function loadCourses() {
    const packet = await api("/courses");
    const state = courseState();
    state.courses = packet.courses || [];
    const list = $("courses-list");
    if (!list) return;
    const listed = displayCourses(state.courses);
    if (!listed.length) {
        list.replaceChildren(node("p", "还没有发布课程。", "empty"));
        return;
    }
    list.replaceChildren(...listed.map(course => {
        const card = node("article", null, "course-card");
        card.append(node("h3", course.title), node("p", course.goal || "", "muted"));
        const meta = node("p", "", "course-card-meta muted");
        // 待审查分两种: 验证没过在等复核, 或来源核实不了 (无内置 Coach 生成记录)。
        const unverified = course.provenance && course.provenance.source === "legacy-unverified";
        meta.textContent = course.slides + " 页" +
            (course.status === "ready" ? " · 已发布" : " · " +
                ({demo: "演示样例", withdrawn: "已撤回"}[course.status] ||
                    (course.status === "needs_review"
                        ? (unverified ? "来源待核实" : "待审查") : course.status)));
        // 学习状态标注: 未学习/学习中/已学习 (手动标记学完)/已通过 (服务端按真实作答判定通过)。
        const learnState = {not_started: "未学习", in_progress: "学习中",
            learned: "已学习", passed: "已通过"}[course.learning_state] || "";
        if (learnState) {
            const tag = node("span", learnState, "tag learn-state-" +
                (course.learning_state || "not_started"));
            card.append(tag);
        }
        card.append(meta);
        if (course.created_at) {
            card.append(node("p", "生成时间：" + String(course.created_at).replace("T", " ").slice(0, 16), "muted"));
        }
        if (course.provenance) {
            card.append(node("p", course.provenance.label + " · " + course.provenance.detail, "muted"));
        }
        const actions = node("div", null, "actions");
        const open = node("button", "查看目录", "button secondary compact");
        open.type = "button";
        open.onclick = () => {
            location.hash = "#courses/" + encodeURIComponent(course.course_id) +
                "/" + course.version;
        };
        actions.append(open);
        if (course.status === "ready" || course.status === "demo") {
            const learn = node("button", course.status === "demo" ? "体验样例" :
                course.learning_state === "in_progress" ? "继续学习" :
                course.learning_state === "learned" ? "复习课程" :
                course.learning_state === "passed" ? "再学一遍" : "开始学习", "button primary compact");
            learn.type = "button";
            learn.onclick = () => startCourse(course.course_id, course.status === "demo", course.version).catch(error => notice(error.message, true));
            actions.append(learn);
            if (course.enrollment_id && course.learning_state === "in_progress") {
                // 手动标记已学完: 只改页面进度口径, 不冒充已通过 (通过仍看真实作答)。
                const mark = node("button", "标记已学完", "button secondary compact");
                mark.type = "button";
                mark.onclick = () => busy(mark, async () => {
                    await api("/enrollments/" + encodeURIComponent(course.enrollment_id) + "/complete", {});
                    await loadCourses();
                    notice("已标记这门课学完。它还没达到通过条件的话, 仍会标注为已学习而非已通过。");
                });
                actions.append(mark);
            }
        } else {
            const draft = node("span", unverified ? "来源待核实, 暂不能学习" :
                "还在审查, 暂不能学习", "tag");
            actions.append(draft);
        }
        const remove = node("button", "删除", "button secondary compact danger");
        remove.type = "button";
        remove.onclick = () => deleteCourse(course, remove);
        actions.append(remove);
        card.append(actions);
        return card;
    }));
}

/* 删整课 (全部版本): 两段式确认 (与通用 armDelete 同口径: 说明 + Esc 取消),
 * 本函数自包含以便课程页独立加载/测试。 */
async function deleteCourse(course, button) {
    if (!course || !course.course_id) return false;
    if (!button || !button.dataset.armed) {
        if (button) {
            button.dataset.armed = "true";
            button.dataset.label = button.textContent;
            button.textContent = "确认删除整课?";
            button.classList.add("armed");
            const disarm = silent => {
                delete button.dataset.armed;
                button.textContent = button.dataset.label || "删除";
                button.classList.remove("armed");
                if (button._disarmKey) {
                    document.removeEventListener?.("keydown", button._disarmKey, true);
                    button._disarmKey = null;
                }
                if (!silent) notice("已取消删除。");
            };
            button._disarmKey = event => {
                if (event.key === "Escape" && button.dataset.armed) {
                    event.preventDefault();
                    disarm(false);
                }
            };
            document.addEventListener?.("keydown", button._disarmKey, true);
            notice("将删除《" + (course.title || course.course_id)
                + "》（全部版本），删除后不可恢复。4 秒内再次点击「确认删除整课」才执行，按 Esc 可取消。");
            setTimeout(() => {
                if (button.dataset.armed) disarm(true);
            }, 4000);
        }
        return false;
    }
    delete button.dataset.armed;
    button.classList.remove("armed");
    if (button._disarmKey) {
        document.removeEventListener?.("keydown", button._disarmKey, true);
        button._disarmKey = null;
    }
    button.disabled = true;
    try {
        await api("/courses/" + encodeURIComponent(course.course_id) + "/delete", {});
    } catch (error) {
        notice(error.message, true);
        button.disabled = false;
        button.textContent = button.dataset.label || "删除";
        return false;
    }
    const message = "已删除《" + (course.title || course.course_id) + "》，全部版本已移除";
    const state = courseState();
    if (state.course && state.course.course_id === course.course_id) {
        state.course = null;
        if (state.enrollment &&
                state.enrollment.course_id === course.course_id) {
            state.enrollment = null;
            state.activityId = "";
        }
    }
    const redirect = location.hash.startsWith("#courses/");
    if (redirect) location.hash = "#courses";
    await loadCourses().catch(error => notice(error.message, true));
    notice(message);
    // 详情页删后回列表的 hashchange 里 showView 会清一次通知, 稍后重申一遍。
    if (redirect) setTimeout(() => notice(message), 150);
    return true;
}

/* 列表展示每个版本各一张卡: 按课程分组、组内按生成时间先后排, 不折叠不合并——
 * 旧版本不消失, 每张卡点开/报名就是那一版。 */
function displayCourses(courses) {
    const time = row => new Date(row.created_at || "").getTime() || 0;
    return [...(courses || [])].sort((a, b) =>
        a.course_id.localeCompare(b.course_id) || time(a) - time(b) || a.version - b.version);
}

/* ------------------------------------------------------------ 生成课程 */

// 只有真终态才停止轮询。partial/needs_review 只是任务暂停, 聚合 status 仍可能是 running;
// 判断是否真的没人跑要看 current_run_id 是否已经指向新的 Run。
const GENERATION_TERMINAL_STATES = ["succeeded", "failed", "cancelled"];
const GENERATION_TASK_LABELS = {
    queued: "已排队", running: "进行中", waiting_task: "等待子任务",
    waiting_user: "等你补充信息", succeeded: "已完成", failed: "未完成",
    partial: "已中断", needs_review: "待处理", cancelled: "已取消",
    awaiting_review: "待审查"
};

function generationIsTerminal(status) {
    return GENERATION_TERMINAL_STATES.includes(status);
}

function generationTaskLabel(status) {
    return GENERATION_TASK_LABELS[status] || status || "";
}

/* task_status 停在 partial/failed/needs_review 时, 只有出现比正在轮询的 Run 更新的
 * current_run_id 才说明另一个标签页/恢复动作已经续跑; 否则就是真的没人跑了。 */
function generationTaskStalled(generation, runId) {
    const observed = runId || generation.run_id || "";
    const current = generation.current_run_id || "";
    const newerRun = Boolean(current && observed && current !== observed);
    const taskStatus = generation.task_status || "";
    if (taskStatus && ["partial", "failed", "needs_review"].includes(taskStatus)) {
        return !newerRun;
    }
    // 旧路径 (无任务绑定) 的 partial/recoverable/awaiting_review 也没有人在跑。
    if (["partial", "recoverable", "interrupted", "awaiting_review"].includes(
            generation.status)) {
        return !newerRun;
    }
    return false;
}

function generationIsLatched(generation, runId) {
    const latch = courseState().generationTerminal;
    if (!latch || !latch.run_id || !latch.status) return false;
    const ids = [generation.run_id, generation.current_run_id, runId].filter(Boolean);
    if (!ids.includes(latch.run_id)) return false;
    return generation.status !== latch.status;
}

function generationLatch(generation, runId) {
    const status = (generation && generation.status) || "";
    if (!generationIsTerminal(status)) return;
    const id = (generation.run_id || generation.current_run_id || runId || "");
    if (id) courseState().generationTerminal = {run_id: id, status};
}

async function startGeneration() {
    const title = ($("gen-title").value || "").trim();
    const goal = ($("gen-goal").value || "").trim();
    if (!title && !goal) {
        notice("先写课程名或学习目标", true);
        return;
    }
    const concepts = splitList($("gen-concepts").value);
    const prerequisites = splitList($("gen-prereq").value);
    const requestId = "gen-" + Date.now() + "-" + Math.random().toString(16).slice(2, 8);
    // 用生成表单里选的模型 (全局选择器同步在 overview 里); 没选到模型时不带,
    // 由服务端回退到已保存的默认模型, 与没配模型时的失败路径一致。
    const selected = app.overview?.model_config;
    const model_config = selected && selected.model
        ? {model: selected.model, effort: selected.effort} : undefined;
    // 篇幅模式: 自动不传范围 (由作者按目标复杂度规划), 其余映射为固定区间随任务契约下发。
    const modeRanges = {short: [6, 8], standard: [10, 16], topic: [18, 28]};
    const slide_range = modeRanges[$("gen-mode")?.value] || undefined;
    const out = await api("/courses/generations", {
        request_id: requestId, title, goal,
        concept_ids: concepts, prerequisites, model_config,
        ...(slide_range ? {slide_range, course_mode: $("gen-mode").value} : {})});
    courseState().generationTerminal = null;
    courseState().generationCancelPending = false;
    courseState().generation = {run_id: out.run_id, agent_task_id: out.agent_task_id,
        executor_version: out.executor_version, status: "queued", issues: []};
    renderGeneration(courseState().generation);
    await pollGeneration(out.run_id);
}

function splitList(text) {
    return String(text || "").split(/[,，、;；]/).map(item => item.trim()).filter(Boolean);
}

/* 同一时间只跟一条轮询。同 run 重复调用 (如取消后想再确认终态) 直接复用现有
 * 轮询 Promise, 不再开第二条; 换 run 时用新的 seq 让旧轮询在下次醒来后退出。 */
function pollGeneration(runId, options) {
    const state = courseState();
    const replace = Boolean(options && options.replace);
    if (!replace && state.pollRunId === runId && state.pollPromise) {
        return state.pollPromise;
    }
    const seq = (state.pollSeq || 0) + 1;
    state.pollSeq = seq;
    state.pollRunId = runId;
    const loop = pollGenerationLoop(runId, seq);
    state.pollPromise = loop;
    const cleanup = () => {
        if (state.pollPromise === loop) {
            state.pollPromise = null;
            state.pollRunId = "";
        }
    };
    loop.then(cleanup, cleanup);
    return loop;
}

async function pollGenerationLoop(runId, seq) {
    // 长生成可达数十分钟: 不能用固定次数上限 (600 次×1 秒先耗尽就会把面板冻在旧状态),
    // 改成按总时长兜底; 单次请求瞬时失败只重试, 不能整条轮询就此死掉。
    const state = courseState();
    const deadline = Date.now() + 3 * 60 * 60 * 1000;
    while (Date.now() < deadline) {
        if (state.pollSeq !== seq || state.pollRunId !== runId) return state.generation;
        let packet;
        try {
            packet = await api("/courses/generations/" + encodeURIComponent(runId));
        } catch (error) {
            if (state.pollSeq !== seq || state.pollRunId !== runId) return state.generation;
            await new Promise(resolve => setTimeout(resolve, 2000));
            continue;
        }
        if (state.pollSeq !== seq || state.pollRunId !== runId) return state.generation;
        const generation = packet.generation || {};
        // 取消/失败终态已经渲染后, 取消前发出的迟到响应不能再把面板改回运行中。
        if (generationIsLatched(generation, runId)) return state.generation;
        state.generation = generation;
        renderGeneration(generation);
        if (generationIsTerminal(generation.status)) {
            generationLatch(generation, runId);
            if (generation.status === "succeeded") await loadCourses();
            return generation;
        }
        // partial/needs_review 且没有更新的 current_run_id: 没人在跑 (如服务重启),
        // 停掉轮询, 面板留给用户点恢复/取消; 若有新 Run 则继续跟到终态。
        if (generationTaskStalled(generation, runId)) return generation;
        await new Promise(resolve => setTimeout(resolve, 1000));
    }
    return state.generation;
}

/* 页面刷新后把未完成的生成面板找回来: 只找在途任务和最近被中断的任务继续轮询。
 * 已失败的历史记录不在此列——本会话内失败时面板本就在场, 刷新后不应把几天前的
 * 失败记录翻出来盖掉当前状态。中断超过一天的 partial/needs_review 同理不再翻。 */
async function restoreGeneration() {
    if (courseState().generation) return;
    const candidates = [];
    for (const status of ["running", "queued", "needs_review", "partial"]) {
        const packet = await api("/coach/tasks?status=" + status).catch(() => null);
        // 查任务期间用户可能已自己点了开始生成: 别用旧任务把新轮询顶掉。
        if (courseState().generation) return;
        for (const task of (packet && packet.tasks) || []) {
            if (!task.current_run_id) continue;
            if (task.intent && !["author_course", "revise_course"].includes(task.intent)) {
                continue;
            }
            if (task.status === "partial" || task.status === "needs_review") {
                const updated = new Date(task.updated_at || "");
                if (Number.isNaN(updated.getTime())
                        || Date.now() - updated.getTime() > 24 * 60 * 60 * 1000) {
                    continue;
                }
            }
            candidates.push(task);
        }
    }
    // 先跟正在跑/排队的任务, 再跟待处理/中断的任务; 同档按创建时间取最近,
    // 同一时刻的旧数据用 updated_at/task_id 兜底, 保证选择可复现。
    const rank = {running: 0, queued: 1, needs_review: 2, partial: 3};
    candidates.sort((a, b) =>
        (rank[a.status] == null ? 9 : rank[a.status])
            - (rank[b.status] == null ? 9 : rank[b.status])
        || String(b.created_at || "").localeCompare(String(a.created_at || ""))
        || String(b.updated_at || "").localeCompare(String(a.updated_at || ""))
        || String(b.task_id || "").localeCompare(String(a.task_id || "")));
    if (candidates.length && !courseState().generation) {
        await pollGeneration(candidates[0].current_run_id);
    }
}

/* 服务重启等原因中断后, 草稿与检查点都还在库里: 调 runs/{id}/resume 续跑
 * (任务已绑定时后端自动转到 AgentTask 续做, 累计用量不重置), 然后继续轮询新 run。 */
async function resumeGeneration(runId, button) {
    if (button) button.disabled = true;
    const out = await api("/coach/runs/" + encodeURIComponent(runId) + "/resume", {});
    if (out && out.resumed === false) {
        notice("该任务正在执行中, 无需重复恢复。");
    } else {
        notice("已恢复执行, 保留已有草稿与进度继续生成。");
    }
    await pollGeneration((out && out.run_id) || runId);
}

/* 取消生成: 任务已绑定时后端走任务树取消并释放预算 (终态, 不能再恢复; 草稿保留在库里),
 * 未绑定走运行时取消。正在生成时尤其需要这个出口, 不能只能干等轮询跑完。
 * 取消成功后直接按终态落屏并打上终态闩锁, 停掉已有轮询而不是再开一条; 迟到响应
 * 只会被 seq/闩锁丢弃, 取消按钮保持禁用直到终态面板替换它。 */
async function cancelGeneration(runId, button) {
    const state = courseState();
    state.generationCancelPending = true;
    if (button) button.disabled = true;
    let out;
    try {
        out = await api("/coach/runs/" + encodeURIComponent(runId) + "/cancel", {});
    } catch (error) {
        state.generationCancelPending = false;
        if (button) button.disabled = false;
        // 取消失败: 按当前状态重绘, 让新渲染出的按钮恢复可用。
        if (state.generation) renderGeneration(state.generation);
        throw error;
    }
    state.generationCancelPending = false;
    const reported = (out && ((out.task && out.task.status)
        || (out.run && out.run.status))) || "";
    const latest = state.generation || {};
    // 取消与完成竞态: 任务已经先到 succeeded/failed 时保留真实终态, 不能涂成已取消。
    if (["succeeded", "failed"].includes(reported)
            || ["succeeded", "failed"].includes(latest.status)) {
        const finalStatus = ["succeeded", "failed"].includes(latest.status)
            ? latest.status : reported;
        const final = {...latest, status: finalStatus, task_status: finalStatus};
        state.generation = final;
        renderGeneration(final);
        notice("任务已经结束, 无需取消。");
        return;
    }
    // 无论当前轮询跟的是旧 run 还是 current_run_id, 本任务只有一个生成面板:
    // 让已有轮询失效, 不再新建第二条。
    state.pollSeq = (state.pollSeq || 0) + 1;
    state.pollRunId = "";
    state.pollPromise = null;
    const previous = state.generation || {};
    const cancelled = {...previous, run_id: previous.run_id || runId,
        status: "cancelled", task_status: "cancelled",
        current_run_id: previous.current_run_id || runId, error: ""};
    state.generation = cancelled;
    generationLatch(cancelled, runId);
    renderGeneration(cancelled);
    notice("已取消生成。");
}

function renderGeneration(generation) {
    const box = $("gen-status");
    if (!box) return;
    // 终态已渲染后, 同一 Run 的迟到非终态响应直接忽略。
    if (generationIsLatched(generation, generation.run_id || "")) return;
    const labels = {queued: "已排队", running: "正在生成", succeeded:
        generation.bundle_status === "demo" ? "演示样例已保存" :
            generation.bundle_status && generation.bundle_status !== "ready" ? "已保存，尚未正式发布" : "已发布",
        awaiting_review: "草稿已保存, 还需要审查", partial: "只完成了一部分",
        failed: "生成失败", cancelled: "已取消", recoverable: "已中断, 可恢复执行或取消",
        interrupted: "已中断, 可恢复执行或取消", needs_review: "待处理"};
    const rows = [];
    const taskStatus = generation.task_status || "";
    // 聚合 status 在任务 partial/needs_review/failed 时仍可能是 running,
    // 别让用户误以为还在生成。
    let headLabel;
    if (generation.status === "cancelled" || taskStatus === "cancelled") {
        headLabel = "已取消";
    } else if (generation.status === "succeeded" || taskStatus === "succeeded") {
        headLabel = labels.succeeded;
    } else if (taskStatus === "failed") {
        headLabel = "任务未完成，草稿与进度已保留，可恢复执行或取消";
    } else if (taskStatus === "needs_review") {
        headLabel = "待处理，草稿已保存，可恢复执行或取消";
    } else if (taskStatus === "partial") {
        headLabel = "已中断，草稿与进度已保留，可恢复执行或取消";
    } else if (taskStatus === "waiting_user") {
        headLabel = "等你补充信息，收到后会继续";
    } else if (taskStatus === "waiting_task") {
        headLabel = "等待子任务完成";
    } else {
        headLabel = labels[generation.status] || generation.status || "";
    }
    rows.push(node("p", headLabel,
        generation.status === "failed" || taskStatus === "failed" ? "muted tone-error" : "muted"));
    if (generation.task_status && generation.task_status !== generation.status) {
        rows.push(node("p", "任务状态: " + generationTaskLabel(generation.task_status) +
            (generation.current_run_id ? " · 当前运行 " + generation.current_run_id : ""), "muted"));
    }
    if (generation.executor_version || generation.agent_task_id) {
        rows.push(node("p", "执行器 " + (generation.executor_version || "?") +
            (generation.agent_task_id ? " · 任务 " + generation.agent_task_id : ""), "muted"));
    }
    if (generation.model_config && generation.model_config.model) {
        let usageLine = generation.model_config.model + " · 思考强度 " +
            (generation.model_config.effort || "默认") + " · " +
            ((generation.usage || {}).model_calls || 0) + " 次模型调用 · " +
            ((generation.usage || {}).total_tokens || 0).toLocaleString() + " tokens";
        if (typeof generation.cache_hit_rate === "number") {
            usageLine += " · 缓存命中 " + Math.round(generation.cache_hit_rate * 1000) / 10 + "%";
        }
        rows.push(node("p", usageLine, "muted"));
    }
    if (generation.course_id) {
        rows.push(node("p", "课程 " + generation.course_id +
            (generation.version ? " · v" + generation.version : ""), "muted"));
    }
    if (generation.stage_progress && generation.stage_progress.length) {
        const bar = node("p", null, "gen-stages");
        for (const item of generation.stage_progress) {
            const mark = item.state === "done" ? "✓ " : item.state === "running" ? "▶ " :
                item.state === "failed" ? "✕ " : "○ ";
            bar.append(node("span", mark + item.label +
                (item.detail ? " · " + item.detail : ""), "gen-stage " + item.state));
        }
        rows.push(bar);
    } else if (generation.stages_done && generation.stages_done.length) {
        rows.push(node("p", "已过关口: " + generation.stages_done.join(" → "), "muted"));
    }
    if (generation.timeline && generation.timeline.length) {
        const list = node("ol", null, "gen-timeline");
        for (const line of generation.timeline) {
            list.append(node("li", line.text,
                "gen-timeline-line " + String(line.type || "").replace(".", "-")));
        }
        rows.push(list);
    }
    if (generation.error) {
        rows.push(node("p", generation.error, "muted tone-error"));
    }
    // 操作入口: 中断/待处理时给恢复+取消, 生成中给取消。有任务绑定时聚合 status 在
    // partial/needs_review 时仍是 running, 须按 task_status 判断; 旧路径无任务绑定则按
    // run 自身状态判断。后端允许除 succeeded/cancelled 外的任务恢复, 这里只对
    // 确实停下来的状态显示恢复, 避免和仍在运行的任务抢方向盘。
    const taskCancelled = taskStatus === "cancelled" || generation.status === "cancelled";
    const actionStatus = taskStatus || generation.status;
    const resumable = !taskCancelled && (generation.agent_task_id
        ? ["partial", "failed", "needs_review"].includes(actionStatus)
        : ["partial", "failed", "recoverable", "interrupted", "awaiting_review"].includes(
            generation.status));
    const activeRun = !taskCancelled
        && ["queued", "running"].includes(generation.status)
        && !["partial", "failed", "needs_review", "succeeded"].includes(taskStatus);
    const actionRunId = generation.current_run_id || generation.run_id || "";
    const cancelling = Boolean(courseState().generationCancelPending);
    if ((resumable || activeRun) && actionRunId) {
        const actions = node("div", null, "actions");
        if (resumable) {
            const resume = node("button", "恢复执行", "button primary compact");
            resume.type = "button";
            resume.disabled = cancelling;
            resume.title = "保留已有草稿与进度, 从最近检查点继续 (累计用量不清零)";
            resume.onclick = () => resumeGeneration(actionRunId, resume)
                .catch(error => { resume.disabled = false; notice(error.message, true); });
            actions.append(resume);
        }
        const cancel = node("button", "取消生成", "button secondary compact danger");
        cancel.type = "button";
        cancel.disabled = cancelling;
        cancel.title = resumable
            ? "放弃这条生成 (任务终结, 不能再恢复执行; 草稿保留在库里)"
            : "停止这次生成 (已保留的草稿与进度不会被删)";
        cancel.onclick = () => cancelGeneration(actionRunId, cancel)
            .catch(error => { cancel.disabled = false; notice(error.message, true); });
        actions.append(cancel);
        rows.push(actions);
    }
    const issues = generation.issues || [];
    if (issues.length) {
        const list = node("ul", null, "issue-list");
        for (const issue of issues) {
            const item = node("li", null, "issue-" + (issue.severity || "error"));
            item.append(node("strong", (issue.issue_id || "") +
                (issue.slide_id ? " · " + issue.slide_id : "")));
            item.append(node("span", issue.evidence_ref || ""));
            if (issue.suggested_fix) {
                item.append(node("span", "建议: " + issue.suggested_fix, "muted"));
            }
            list.append(item);
        }
        rows.push(list);
    }
    box.replaceChildren(...rows);
    generationLatch(generation, "");
    const timeline = box.querySelector(".gen-timeline");
    if (timeline) timeline.scrollTop = timeline.scrollHeight;
}

async function openCourse(courseId, wantedVersion) {
    const state = courseState();
    if (!state.courses.some(item => item.course_id === courseId)) {
        const catalog = await api("/courses");
        state.courses = catalog.courses || [];
    }
    // 默认开时间上最新的一版 (深链接不带版本时); 卡片点入自带版本则用那一版。
    const rows = displayCourses(state.courses).filter(item => item.course_id === courseId);
    const listed = rows[rows.length - 1];
    const version = wantedVersion || (listed && listed.version) || 1;
    const packet = await api("/courses/" + encodeURIComponent(courseId) + "/versions/" + version);
    state.course = packet;
    state.version = packet.version;
    const title = $("course-title");
    if (title) title.textContent = packet.title;
    const goal = $("course-goal");
    if (goal) goal.textContent = (packet.goal || "") +
        (packet.provenance ? " · " + packet.provenance.label + " · " + packet.provenance.detail : "");
    const start = $("course-start");
    if (start) {
        start.disabled = packet.status !== "ready" && packet.status !== "demo";
        start.textContent = packet.status === "demo" ? "体验样例" :
            packet.status === "ready" ? "开始学习" :
            (packet.provenance && packet.provenance.source === "legacy-unverified"
                ? "来源待核实" : "尚未正式发布");
    }
    const remove = $("course-delete");
    if (remove) {
        remove.disabled = false;
        delete remove.dataset.armed;
        remove.textContent = "删除整课";
        remove.onclick = () =>
            deleteCourse({course_id: packet.course_id, title: packet.title}, remove);
    }
    const outline = $("course-outline");
    if (outline) {
        outline.replaceChildren(...courseSlides().map((slide, index) => {
            const row = node("div", null, "outline-row");
            row.append(node("span", String(index + 1).padStart(2, "0"), "outline-no"));
            row.append(node("strong", slide.title));
            row.append(node("span", slideTypeName(slide.type), "tag"));
            return row;
        }));
    }
}

function slideTypeName(type) {
    return {concept: "概念", demonstration: "演示", prediction: "预测",
        exercise: "练习", comparison: "比较", recap: "回顾"}[type] || type || "";
}

async function startCourse(courseId, demo = false, version) {
    const body = {course_id: courseId};
    if (demo) body.allow_demo = true;
    if (version) body.course_version = version;
    const packet = await api("/enrollments", body);
    const enrollment = packet.enrollment;
    const slideId = (packet.activity && packet.activity.payload &&
        packet.activity.payload.slide_id) || "slide-01";
    location.hash = "#learn/" + encodeURIComponent(enrollment.enrollment_id) + "/" +
        encodeURIComponent(slideId);
}

/* ------------------------------------------------------------ 学习页 */

async function loadEnrollment(enrollmentId, slideId) {
    const state = courseState();
    coachBind("learn");
    const request = ++state.request;
    const packet = await api("/enrollments/" + encodeURIComponent(enrollmentId));
    if (request !== state.request) return;
    state.enrollment = packet.enrollment;
    state.course = packet.course;
    state.version = packet.course.version;
    state.progress = packet.progress;
    state.outcome = packet.outcome;
    state.activityId = (packet.activities && packet.activities[0] &&
        packet.activities[0].activity_id) || "";
    state.enrollmentActivities = packet.activities || [];
    const slides = courseSlides();
    const wanted = slides.find(slide => slide.slide_id === slideId);
    state.slideId = wanted ? wanted.slide_id : (slides[0] ? slides[0].slide_id : "");
    enterSlideState();
    renderCourseHeader();
    renderThumbs();
    renderSlide();
    renderOutcome();
    coachPanel.activityId = state.activityId;
    coachPanel.context = {
        enrollment_id: state.enrollment.enrollment_id,
        course_id: state.enrollment.course_id,
        course_version: state.enrollment.course_version,
        slide_id: state.slideId
    };
    syncCourseContext();
    await coachResolve(coachPanel.context).catch(error => notice(error.message, true));
    syncCourseContext();
    markPageViewedOnce();
}

/* 切页时重置本页操作状态 (模式/选择/演示), 但已下发提示级别从活动记录恢复:
 * 刷新或返回本页不能洗掉已看提示的事实 (UX-06)。 */
function enterSlideState() {
    const state = courseState();
    stopDemoPlayback();
    state.step = 0;
    state.demoFrame = -1;
    state.marks = [];
    state.answer = "";
    state.selectedPoints = [];
    state.pointedCoords = [];
    state.countAnswer = "";
    state.choiceAnswer = "";
    state.attemptId = "";
    const slide = courseSlide(state.slideId);
    const kind = slideKind(slide);
    const answerable = ["single_move", "mark_points", "count_prediction",
        "choice_prediction"].includes(kind);
    state.mode = answerable ? "answer" : "observe";
    const activity = ((state.enrollmentActivities || [])[0]) || null;
    const entry = (((activity && activity.payload) || {}).slides || {})[state.slideId] || {};
    state.hintLevel = Number(entry.hint_level || 0);
}

function markPageViewedOnce() {
    const state = courseState();
    const slideId = state.slideId;
    const enrollmentId = state.enrollment?.enrollment_id || "";
    if (!slideId || state.viewedSlides[slideId] === enrollmentId) return;
    state.viewedSlides[slideId] = enrollmentId;
    markPageViewed();
}

/* 把当前页面操作 (页/步/已指点/已选作答) 同步进教练上下文并渲染可移除标签。
 * 发送时 coachSend 取上下文快照冻结; 之后翻页/落子不改已发消息的来源 (UX-13)。 */
function syncCourseContext() {
    const state = courseState();
    if (typeof coachPanel === "undefined" || !coachPanel.context) return;
    if (state.enrollment) coachPanel.context.enrollment_id = state.enrollment.enrollment_id;
    coachPanel.context.course_id = state.enrollment?.course_id || coachPanel.context.course_id;
    coachPanel.context.course_version = state.enrollment?.course_version;
    coachPanel.context.slide_id = state.slideId;
    const slide = courseSlide(state.slideId);
    const interaction = slideInteraction(slide);
    if (interaction.interaction_id) {
        coachPanel.context.interaction_id = interaction.interaction_id;
    } else {
        delete coachPanel.context.interaction_id;
    }
    if (state.demoFrame >= 0) coachPanel.context.step_index = state.demoFrame;
    else if (state.step > 0) coachPanel.context.step_index = state.step - 1;
    else delete coachPanel.context.step_index;
    const pointed = (state.pointedCoords || []).slice();
    const selected = (state.selectedPoints && state.selectedPoints.length)
        ? state.selectedPoints.slice()
        : (state.answer ? [state.answer] : []);
    const coords = pointed.length ? pointed : selected;
    if (coords.length) {
        coachPanel.context.selected_coords = coords;
        coachPanel.context.selected_coord = coords[coords.length - 1];
    } else {
        delete coachPanel.context.selected_coords;
        delete coachPanel.context.selected_coord;
    }
    if (state.attemptId) coachPanel.context.attempt_id = state.attemptId;
    renderContextChips();
}

function renderContextChips() {
    if (typeof coachPanel === "undefined" || !coachPanel.prefix) return;
    const box = $(coachPanel.prefix + "-context-chips");
    if (!box) return;
    const state = courseState();
    const slide = courseSlide(state.slideId);
    const chips = [];
    if (slide) chips.push({label: "第" + (courseSlides().findIndex(s => s.slide_id === slide.slide_id) + 1) + "页·" + slide.title, clear: null});
    const stepIdx = coachPanel.context.step_index;
    if (typeof stepIdx === "number" && stepIdx >= 0) {
        chips.push({label: "教学第" + (stepIdx + 1) + "步", clear: () => {
            state.demoFrame = -1; state.step = Math.min(state.step, stepIdx);
        }});
    }
    const coords = coachPanel.context.selected_coords || [];
    if (coords.length) {
        chips.push({label: "已指 " + coords.join("、"), clear: () => {
            state.pointedCoords = []; state.selectedPoints = [];
            state.answer = ""; state.marks = [];
            const input = $("slide-answer-input");
            if (input) input.value = "";
        }});
    }
    if (state.hintLevel) {
        chips.push({label: "已看提示 " + state.hintLevel + " 级", clear: null});
    }
    box.replaceChildren(...chips.map(chip => {
        const el = node("span", chip.label, "context-chip");
        if (!chip.clear) return el;
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = "×";
        button.title = "移除这个引用";
        button.onclick = () => { chip.clear(); syncCourseContext(); renderSlide(); };
        el.append(button);
        return el;
    }));
}

function renderCourseHeader() {
    const state = courseState();
    const title = $("learn-title");
    if (title) title.textContent = ((state.course && state.course.title) || "课程") +
        (state.course && state.course.provenance && state.course.provenance.source !== "builtin-coach"
            ? " · " + state.course.provenance.label : "");
    const progress = $("learn-progress-text");
    if (progress && state.progress) {
        // 与页内「当前页 x / 共 y 页」的页码角标区分: 这里是已学进度。
        progress.textContent = "已学 " + (state.progress.done_slides || 0) + " / 共 " +
            (state.progress.total_slides || 0) + " 页 · 版本 v" + state.version;
    }
}

function renderThumbs() {
    const box = $("learn-thumbs");
    if (!box) return;
    const state = courseState();
    const stateBySlide = new Map((state.progress && state.progress.slides || [])
        .map(item => [item.slide_id, item.state || (item.done ? "viewed" : "none")]));
    const stateNames = {independent: "独立完成", hinted: "提示后完成",
        attempted: "已尝试", seen_hint: "看过提示", viewed: "已浏览", none: ""};
    box.replaceChildren(...courseSlides().map((slide, index) => {
        const slideState = stateBySlide.get(slide.slide_id) || "none";
        const button = node("button", null, "slide-thumb" +
            (slide.slide_id === state.slideId ? " current" : "") +
            (slideState === "independent" ? " done" : ""));
        button.type = "button";
        button.append(node("span", String(index + 1), "thumb-no"));
        button.append(node("span", slide.title, "thumb-title"));
        if (stateNames[slideState]) {
            button.append(node("span", stateNames[slideState], "thumb-state muted"));
        }
        button.onclick = () => gotoSlide(slide.slide_id);
        return button;
    }));
}

function renderSlide() {
    const state = courseState();
    const slide = courseSlide(state.slideId);
    const title = $("slide-title");
    const narration = $("slide-narration");
    const index = $("slide-index");
    const slides = courseSlides();
    const position = slides.findIndex(item => item.slide_id === state.slideId);
    if (title) title.textContent = slide ? slide.title : "";
    if (narration) narration.textContent = slide ? slide.narration : "";
    if (index) index.textContent = slide ? (position + 1) + " / " + slides.length : "";
    const slideChanged = lastRenderedSlideId !== state.slideId;
    if (slideChanged) {
        // 切页: 演示与本页选择不带过去 (状态已在 enterSlideState 重置); 反馈清空。
        state.transferProblem = null;
        lastRenderedSlideId = state.slideId;
        const feedback0 = $("slide-feedback");
        if (feedback0) { feedback0.textContent = ""; delete feedback0.dataset.tone; }
    }
    // 本页学习任务条: 明确"现在要做什么", 取自互动契约 prompt 或页型默认任务。
    const task = $("slide-task");
    if (task) task.textContent = slide ? defaultTaskText(slide) : "";
    const kind = slideKind(slide);
    const answerable = ["single_move", "mark_points", "count_prediction",
        "choice_prediction"].includes(kind);
    renderModeBar(slide, answerable);
    const inAnswerMode = answerable && state.mode === "answer";
    const answerBox = $("slide-answer");
    if (answerBox) answerBox.hidden = !inAnswerMode;
    if (inAnswerMode) renderAnswerControls(slide, kind);
    for (const id of ["slide-submit", "slide-hint"]) {
        const button = $(id);
        if (button) button.hidden = !inAnswerMode;
    }
    const replay = $("slide-replay");
    if (replay) replay.hidden = !(slide && (slide.steps || []).length >= 2);
    renderDemoControls(slide);
    const steps = $("slide-steps");
    const frames = buildDemoFrames(slide);
    const currentStepIdx = state.demoFrame >= 0 && frames[state.demoFrame]
        ? frames[state.demoFrame].stepIndex : state.step - 1;
    if (steps) {
        const rows = (slide && slide.steps || []).map((step, i) => {
            const row = node("button", null, "slide-step" +
                (i < currentStepIdx ? " done" : "") +
                (i === currentStepIdx ? " current" : ""));
            row.type = "button";
            row.append(node("span", stepLabel(step), "step-action"));
            row.append(node("span", step.text ? "" : ("第 " + (i + 1) + " 步"), "muted"));
            row.title = "定位到这一步重新看";
            row.onclick = () => gotoStep(i);
            return row;
        });
        const frame = state.demoFrame >= 0 ? frames[state.demoFrame] : null;
        if (frame && frame.note) rows.push(node("p", frame.note, "muted slide-note"));
        steps.replaceChildren(...rows);
    }
    enable("slide-prev", position > 0);
    enable("slide-next", position >= 0 && position < slides.length - 1);
    if (!courseBoard) courseBoard = new Board("course-board", pickCourseCoord);
    // 无棋盘页 (封面/回顾等纯文字页) 不渲染空棋盘区; 迁移题覆盖时照常显示。
    const boardStage = $("slide-board-stage");
    if (boardStage) boardStage.hidden = !(courseMaterial(slide) || state.transferProblem);
    if (!state.transferProblem) {
        if (state.demoFrame >= 0 && frames[state.demoFrame]) {
            renderDemoFrame();
        } else {
            const material = courseMaterial(slide);
            courseBoard.render((material && material.position) || {size: 9, board: []},
                {playable: true, markers: state.marks});
        }
    }
    const input = $("slide-answer-input");
    if (input && kind === "single_move") input.value = state.answer;
    syncCourseContext();
}

/* 棋盘模式条: 观察 / 作答 / 指给教练, 当前模式在棋盘旁持续可见 (§3.1)。 */
function renderModeBar(slide, answerable) {
    const bar = $("slide-modebar");
    if (!bar) return;
    const state = courseState();
    bar.hidden = !(courseMaterial(slide) || state.transferProblem);
    if (bar.hidden) { bar.replaceChildren(); return; }
    const modes = [{id: "observe", label: "观察"}];
    if (answerable) modes.push({id: "answer", label: "作答"});
    modes.push({id: "point", label: "指给教练看"});
    bar.replaceChildren(...modes.map(mode => {
        const button = node("button", mode.label, "mode-btn");
        button.type = "button";
        button.setAttribute("aria-pressed", state.mode === mode.id ? "true" : "false");
        button.onclick = () => setBoardMode(mode.id);
        return button;
    }));
    const hint = node("span", state.mode === "point"
        ? "点棋盘上的位置, 然后一键生成问题发给教练"
        : state.mode === "answer" ? "选择会以中性标记显示, 提交后才判定"
        : "点棋块看它和气, 不会算作答", "muted");
    bar.append(hint);
    if (state.mode === "point" && state.pointedCoords.length) {
        const ask = node("button", "问教练这 " + state.pointedCoords.length + " 个点",
            "button primary compact");
        ask.type = "button";
        ask.onclick = () => {
            const coords = state.pointedCoords.join("、");
            const inputId = (typeof coachPanel !== "undefined" && coachPanel.prefix)
                ? coachPanel.prefix + "-coach-question" : "learn-coach-question";
            const input = $(inputId);
            if (input) {
                input.value = "我标的这几个点（" + coords + "）是怎么回事？";
                input.focus();
            }
            syncCourseContext();
        };
        bar.append(ask);
    }
}

function setBoardMode(mode) {
    const state = courseState();
    stopDemoPlayback();
    state.mode = mode;
    state.demoFrame = -1;
    renderSlide();
}

/* 作答控件按互动类型: 单坐标用坐标输入框; 标点显示已选数与清空; 计数数字输入; 选项按钮。 */
function renderAnswerControls(slide, kind) {
    const state = courseState();
    const field = $("slide-answer-field");
    const extra = $("slide-answer-extra");
    if (!field || !extra) return;
    extra.replaceChildren();
    const inputLabel = field.querySelector("input") ? field.childNodes[0] : null;
    if (kind === "mark_points") {
        if (field) field.hidden = true;
        const info = node("span", "已选 " + state.selectedPoints.length + " 个点"
            + (state.selectedPoints.length ? "：" + state.selectedPoints.join("、") : ""), "muted");
        const clear = node("button", "清空重选", "button secondary compact");
        clear.type = "button";
        clear.onclick = () => {
            state.selectedPoints = []; state.marks = []; state.attemptId = "";
            renderSlide();
        };
        extra.append(info, clear);
    } else if (kind === "count_prediction") {
        if (field) field.hidden = true;
        const wrap = node("label", "数量 ", "field");
        const countInput = document.createElement("input");
        countInput.type = "number";
        countInput.min = "0";
        countInput.max = "25";
        countInput.value = state.countAnswer || "";
        countInput.setAttribute("aria-label", "填写数量");
        countInput.oninput = () => { state.countAnswer = countInput.value; state.attemptId = ""; };
        countInput.addEventListener("keydown", event => {
            if (event.key === "Enter") {
                event.preventDefault();
                submitSlide().catch(error => notice(error.message, true));
            }
        });
        wrap.append(countInput);
        extra.append(wrap);
        const opts = slideInteraction(slide).input?.options || [];
        if (opts.length) {
            const row = node("span", null, "actions");
            for (const value of opts) {
                const b = node("button", String(value), "button secondary compact");
                b.type = "button";
                b.onclick = () => {
                    state.countAnswer = String(value); state.attemptId = "";
                    renderSlide();
                };
                row.append(b);
            }
            extra.append(row);
        }
    } else if (kind === "choice_prediction") {
        if (field) field.hidden = true;
        const opts = slideInteraction(slide).input?.options || [];
        const row = node("span", null, "actions");
        for (const opt of opts) {
            const b = node("button", opt.label || opt.id,
                "button compact" + (state.choiceAnswer === opt.id ? " primary" : " secondary"));
            b.type = "button";
            b.setAttribute("aria-pressed", state.choiceAnswer === opt.id ? "true" : "false");
            b.onclick = () => { state.choiceAnswer = opt.id; state.attemptId = ""; renderSlide(); };
            row.append(b);
        }
        extra.append(row);
    } else {
        if (field) field.hidden = false;
        if (inputLabel) inputLabel.textContent = "你的落点";
    }
}

function pickCourseCoord(coord) {
    const state = courseState();
    if (state.transferProblem) {
        state.transferAnswer = coord;
        if (typeof courseBoard !== "undefined" && courseBoard) {
            courseBoard.render(state.transferProblem.position || {size: 19, board: []},
                {playable: true, markers: [{coord, mark: "selected"}]});
        }
        return;
    }
    const slide = courseSlide(state.slideId);
    // 学生点选/提问时暂停自动播放 (§3.2)。
    stopDemoPlayback();
    state.demoFrame = -1;
    const kind = slideKind(slide);
    if (state.mode === "point") {
        // 指给教练: 只记录引用, 不成为答案/落子 (§3.1)。
        const at = state.pointedCoords.indexOf(coord);
        if (at >= 0) state.pointedCoords.splice(at, 1);
        else state.pointedCoords.push(coord);
        state.marks = state.pointedCoords.map(c => ({coord: c, mark: "demo"}));
        syncCourseContext();
        renderSlide();
        return;
    } else if (state.mode === "answer") {
        state.attemptId = "";
        if (kind === "mark_points") {
            const at = state.selectedPoints.indexOf(coord);
            if (at >= 0) state.selectedPoints.splice(at, 1);
            else state.selectedPoints.push(coord);
            state.marks = state.selectedPoints.map(c => ({coord: c, mark: "selected"}));
            renderSlide();
            return;
        }
        if (kind === "single_move") {
            if (state.answer === coord) {
                // 再点已选落点 = 撤回选择。
                state.answer = "";
                state.marks = [];
            } else {
                state.answer = coord;
                state.marks = [{coord, mark: "selected"}];
            }
            const input = $("slide-answer-input");
            if (input) input.value = state.answer;
            syncCourseContext();
            renderSlide();
            return;
        }
        // count/choice 作答不靠棋盘点选; 点选只更新指点引用。
        if (kind === "count_prediction" || kind === "choice_prediction") {
            state.pointedCoords = [coord];
        }
    } else {
        // 观察: 点到棋块描出整块并标气 (教练演示色), 点空点切换一个标记; 不是作答。
        const material = courseMaterial(slide);
        const targets = (material && material.targets) || {};
        const hit = Object.values(targets).find(target => (target.stones || []).includes(coord));
        if (hit) {
            state.marks = (hit.stones || []).map(c => ({coord: c, mark: "demo", ring: true}))
                .concat((hit.liberties || []).map(c => ({coord: c, mark: "note"})));
        } else {
            // 空点标记可再次点击撤回 (此前是过滤后无条件加回, 永远删不掉)。
            const at = state.marks.findIndex(mark => mark.coord === coord && mark.mark === "note");
            if (at >= 0) state.marks.splice(at, 1);
            else state.marks.push({coord, mark: "note"});
        }
    }
    // 点选即退出演示并回到原图重画 (不能留在变化终局上误以为是原局面)。
    syncCourseContext();
    renderSlide();
}

function gotoSlide(slideId) {
    const state = courseState();
    if (!state.enrollment) return;
    location.hash = "#learn/" + encodeURIComponent(state.enrollment.enrollment_id) + "/" +
        encodeURIComponent(slideId);
}

/* 演示时间线 (§3.2): 每一步先从素材局面重建 (不靠画面叠加), 变化按手展开。
 * 帧 = {stepIndex, board, marks, label, note?, action, target_ref}。
 * 后退/定位/重播只改变帧号, 不发学习事件、不改正式作答。 */
/* 目标引用解析: 先按名字, 再按"坐标落在哪个目标组", 最后按坐标在局面里算同色连通块。
 * 作者常把 highlight/mark 的 target_ref 写成坐标 (如 H9), 只按名字查会丢标记。 */
function targetGroupAt(material, ref) {
    if (!material || !ref) return null;
    const targets = material.targets || {};
    if (targets[ref]) return targets[ref];
    const byStone = Object.values(targets).find(t => (t.stones || []).includes(ref));
    if (byStone) return byStone;
    const pos = material.position;
    if (!pos || !pos.board || !pos.board.length) return null;
    const size = pos.size || pos.board.length;
    const cols = "ABCDEFGHJKLMNOPQRSTUVWXYZ";
    const x = cols.indexOf(String(ref)[0]);
    const y = size - Number(String(ref).slice(1));
    if (x < 0 || y < 0 || y >= size || x >= size) return null;
    const startRow = pos.board[y];
    if (!startRow || x >= startRow.length) return null;
    const color = startRow[x];
    if (!color) return null;
    const stones = [];
    const liberties = new Set();
    const seen = new Set([x + "," + y]);
    const stack = [[x, y]];
    const human = (cx, cy) => cols[cx] + (size - cy);
    while (stack.length) {
        const [cx, cy] = stack.pop();
        stones.push(human(cx, cy));
        for (const [nx, ny] of [[cx - 1, cy], [cx + 1, cy], [cx, cy - 1], [cx, cy + 1]]) {
            if (nx < 0 || ny < 0 || nx >= size || ny >= size) continue;
            const nrow = pos.board[ny];
            if (!nrow || nx >= nrow.length) continue;
            const value = nrow[nx];
            if (!value) liberties.add(human(nx, ny));
            else if (value === color && !seen.has(nx + "," + ny)) {
                seen.add(nx + "," + ny);
                stack.push([nx, ny]);
            }
        }
    }
    return {stones, liberties: [...liberties]};
}

function buildDemoFrames(slide) {
    if (!slide) return [];
    const material = courseMaterial(slide);
    const position = (material && material.position) || {size: 9, board: []};
    const frames = [];
    (slide.steps || []).forEach((step, stepIndex) => {
        const action = step.action;
        const target = targetGroupAt(material, step.target_ref);
        if (action === "highlight_group" && target) {
            frames.push({stepIndex, action, board: position,
                marks: (target.stones || []).map(c => ({coord: c, mark: "demo", ring: true})),
                label: "教学 " + (stepIndex + 1) + "/" + (slide.steps || []).length});
        } else if (action === "highlight_group"
                && /^[A-Ha-h](?:[1-9]|1[0-9])$/.test(step.target_ref || "")) {
            // 引用直接指空点 (如枷点本身): 把那个点圈出来, 不因没有棋子而丢步。
            frames.push({stepIndex, action, board: position,
                marks: [{coord: step.target_ref.toUpperCase(), mark: "demo", ring: true}],
                label: "教学 " + (stepIndex + 1) + "/" + (slide.steps || []).length});
        } else if (action === "mark_liberties" && target) {
            frames.push({stepIndex, action, board: position,
                marks: (target.stones || []).map(c => ({coord: c, mark: "demo", ring: true}))
                    .concat((target.liberties || []).map(c => ({coord: c, mark: "note"}))),
                label: "教学 " + (stepIndex + 1) + "/" + (slide.steps || []).length
                    + ((target.liberties || []).length
                        ? " · 气 " + target.liberties.length + " 个" : "")});
        } else if (action === "play_variation") {
            const variation = (material && material.variations || []).find(
                item => item.variation_id === step.target_ref);
            const states = (variation && variation.states) || [];
            if (states.length > 1) {
                states.slice(1).forEach((boardState, hand) => {
                    const played = (boardState.moves || [])[boardState.moves.length - 1];
                    const marks = played ? [{coord: played.coord, mark: "demo", ring: true}] : [];
                    frames.push({stepIndex, action, board: boardState, marks,
                        label: "教学 " + (stepIndex + 1) + "/" + (slide.steps || []).length
                            + " · 变化第 " + (hand + 1) + " 手"
                            + (played ? " · " + (played.color === "w" ? "白" : "黑") + " " + played.coord : "")
                            + (boardState.captured ? " · 提子 " + boardState.captured : "")});
                });
            } else {
                frames.push({stepIndex, action, board: position, marks: [], label: ""});
            }
        } else if (action === "show_annotation") {
            const note = (material && material.notes || []).find(
                item => item.note_id === step.target_ref);
            frames.push({stepIndex, action, board: position, marks: [],
                note: note ? note.text : "", label: ""});
        } else if (action === "seek_position") {
            const marks = /^[A-Ha-h](?:[1-9]|1[0-9])$/.test(step.target_ref || "")
                ? [{coord: step.target_ref.toUpperCase(), mark: "demo", ring: true}] : [];
            frames.push({stepIndex, action, board: position, marks, label: ""});
        } else {
            frames.push({stepIndex, action, target_ref: step.target_ref,
                board: position, marks: [], label: ""});
        }
    });
    return frames;
}

function renderDemoControls(slide) {
    const box = $("slide-demo-controls");
    if (!box) return;
    const state = courseState();
    const frames = buildDemoFrames(slide);
    box.hidden = !frames.length;
    if (!frames.length) { box.replaceChildren(); return; }
    const at = state.demoFrame;
    const frame = at >= 0 ? frames[at] : null;
    const label = node("span", (frame && frame.label) ||
        ("教学 " + Math.min(state.step, (slide.steps || []).length) + "/" +
            (slide.steps || []).length +
            (at < 0 ? " · 点「下一步」或「播放」开始" : "")), "demo-frame-label");
    const prev = node("button", "上一步", "button secondary compact");
    prev.type = "button";
    prev.disabled = at < 0;
    prev.onclick = () => gotoDemoFrame(at - 1);
    const play = node("button", state.demoPlaying ? "暂停" : "播放",
        "button secondary compact");
    play.type = "button";
    // 末帧不禁用播放: toggleDemoPlay 在末帧会从头重播。
    play.disabled = !frames.length;
    play.onclick = () => toggleDemoPlay();
    const next = node("button", "下一步", "button secondary compact");
    next.type = "button";
    next.disabled = at >= frames.length - 1;
    next.onclick = () => gotoDemoFrame(Math.min(at + 1, frames.length - 1));
    const speed = node("button", state.demoSpeed + "x 速度", "button secondary compact");
    speed.type = "button";
    speed.onclick = () => {
        state.demoSpeed = state.demoSpeed >= 2 ? 1 : state.demoSpeed * 2;
        if (state.demoPlaying) { stopDemoPlayback(); startDemoPlayback(); }
        renderSlide();
    };
    const restart = node("button", "重播", "button secondary compact");
    restart.type = "button";
    restart.onclick = () => replaySlide();
    const backOriginal = node("button", "返回原图", "button secondary compact");
    backOriginal.type = "button";
    backOriginal.disabled = at < 0;
    backOriginal.title = "回到这页的初始局面 (演示里的落子不算正式作答)";
    backOriginal.onclick = () => {
        stopDemoPlayback();
        state.demoFrame = -1;
        state.step = 0;
        renderSlide();
    };
    box.replaceChildren(label, prev, play, next, speed, restart, backOriginal);
}

function renderDemoFrame() {
    const state = courseState();
    const slide = courseSlide(state.slideId);
    const frames = buildDemoFrames(slide);
    const frame = frames[state.demoFrame];
    if (!frame || !courseBoard) return;
    courseBoard.render(frame.board, {playable: true, markers: frame.marks || []});
    // 进入特定帧的副作用 (只在真正落到该帧时触发一次, 定位不重复发作答事件)。
    if (frame.action === "assign_exercise") {
        const kind = slideKind(slide);
        if (["single_move", "mark_points", "count_prediction", "choice_prediction"].includes(kind)) {
            state.mode = "answer";
        }
    } else if (frame.action === "ask_question") {
        const input = $("learn-coach-question");
        if (input) input.focus();
    } else if (frame.action === "show_hint") {
        requestHint().catch(() => {});
    } else if (frame.action === "navigate_slide" && frame.target_ref) {
        gotoSlide(frame.target_ref);
    }
}

function gotoDemoFrame(index) {
    const state = courseState();
    const slide = courseSlide(state.slideId);
    const frames = buildDemoFrames(slide);
    if (!frames.length) return;
    stopDemoPlayback();
    if (index < 0) {
        // 上一步退过第一帧 = 回到原图。
        state.demoFrame = -1;
        state.step = 0;
        renderSlide();
        return;
    }
    state.demoFrame = Math.max(0, Math.min(index, frames.length - 1));
    state.step = frames[state.demoFrame].stepIndex + 1;
    renderSlide();
}

function gotoStep(stepIndex) {
    const state = courseState();
    const slide = courseSlide(state.slideId);
    const frames = buildDemoFrames(slide);
    const at = frames.findIndex(frame => frame.stepIndex === stepIndex);
    if (at >= 0) gotoDemoFrame(at);
    else { state.step = stepIndex + 1; renderSlide(); }
}

function startDemoPlayback() {
    const state = courseState();
    const slide = courseSlide(state.slideId);
    const frames = buildDemoFrames(slide);
    if (!frames.length) return;
    state.demoPlaying = true;
    // 异步素材/切页防护: 定时器回调校验当前页仍是启动页。
    const homeSlideId = state.slideId;
    state.demoTimer = setInterval(() => {
        if (state.slideId !== homeSlideId) { stopDemoPlayback(); return; }
        if (state.demoFrame >= frames.length - 1) { stopDemoPlayback(); renderSlide(); return; }
        state.demoFrame += 1;
        state.step = frames[state.demoFrame].stepIndex + 1;
        renderSlide();
    }, Math.round(950 / state.demoSpeed));
}

function stopDemoPlayback() {
    const state = courseState();
    if (state.demoTimer) { clearInterval(state.demoTimer); state.demoTimer = null; }
    state.demoPlaying = false;
}

function toggleDemoPlay() {
    const state = courseState();
    if (state.demoPlaying) { stopDemoPlayback(); renderSlide(); return; }
    const slide = courseSlide(state.slideId);
    const frames = buildDemoFrames(slide);
    if (state.demoFrame < 0 || state.demoFrame >= frames.length - 1) {
        state.demoFrame = -1; state.step = 0;
    }
    startDemoPlayback();
    renderSlide();
}

/* 重播: 回到第一帧并自动播放 (不发学习事件, P3.2)。 */
async function replaySlide() {
    const state = courseState();
    const slide = courseSlide(state.slideId);
    stopDemoPlayback();
    state.step = 0;
    state.demoFrame = -1;
    state.marks = [];
    renderSlide();
    gotoDemoFrame(0);
    startDemoPlayback();
    renderSlide();
}

/* 兼容旧入口: 定位到第 index 个教学步 (ai.js 的旧测试/调用若有)。 */
async function playStep(index) {
    gotoStep(index);
}

/* ------------------------------------------------------------ 学习事件 */

function newAttemptId() {
    return "att-" + Date.now() + "-" + Math.random().toString(16).slice(2, 8);
}

function slideFeedbackText(packet, slide, kind) {
    const verdict = packet.verdict || (packet.event && packet.event.correct ? "correct" : "wrong");
    const detail = packet.detail || {};
    const fb = (packet.feedback && typeof packet.feedback === "object") ? packet.feedback : {};
    if (verdict === "correct") {
        return {text: fb.correct || "对了, 这一步做对了。", tone: "ok"};
    }
    if (verdict === "illegal") {
        return {text: "这个选择不能提交: " + (detail.reason || "坐标不合法"), tone: "error"};
    }
    if (verdict === "unknown") {
        return {text: "这一步暂时没有自动判定。把你的想法发给教练, 他会按实际尝试回答。", tone: ""};
    }
    if (kind === "mark_points") {
        const parts = [];
        if (detail.missing_count) parts.push("还漏了 " + detail.missing_count + " 个");
        if (detail.extra_count) parts.push("多选了 " + detail.extra_count + " 个");
        return {text: "还不对。" + (parts.length ? parts.join(", ") + ", 再看看目标棋块相邻的空点。" : ""),
            tone: "error"};
    }
    return {text: fb.wrong || "还不是这一步要的答案。再看一遍题目要求和你选的位置。", tone: "error"};
}

async function submitSlide(answerOverride) {
    const state = courseState();
    const slide = courseSlide(state.slideId);
    if (!slide || !state.activityId) return;
    const kind = slideKind(slide);
    let response = null;
    if (kind === "mark_points") {
        if (!state.selectedPoints.length) {
            notice("先点选要标的点 (可多选, 点过的再点一次取消)。", true);
            return;
        }
        response = {type: "coords", coords: state.selectedPoints.slice()};
    } else if (kind === "count_prediction") {
        const raw = String(state.countAnswer ?? "").trim();
        if (!raw || !/^\d+$/.test(raw)) {
            notice("先填一个数量再提交。", true);
            return;
        }
        response = {type: "count", value: Number(raw)};
    } else if (kind === "choice_prediction") {
        if (!state.choiceAnswer) {
            notice("先选一个选项再提交。", true);
            return;
        }
        response = {type: "choice", value: state.choiceAnswer};
    } else {
        const value = String(answerOverride ?? state.answer ?? "").trim();
        if (!value) {
            notice("先在棋盘上点一个落点, 或者直接输入坐标。", true);
            return;
        }
        response = {type: "coord", coord: value};
        state.answer = value;
    }
    if (!state.attemptId) state.attemptId = newAttemptId();
    const requestId = "slide-" + slide.slide_id + "-" + state.attemptId;
    const feedback = $("slide-feedback");
    let packet;
    try {
        packet = await api("/activities/" + encodeURIComponent(state.activityId) + "/events", {
            request_id: requestId,
            kind: "exercise_submitted",
            slide_id: slide.slide_id,
            interaction_id: slideInteraction(slide).interaction_id,
            attempt_id: state.attemptId,
            response,
            hint_level: state.hintLevel,
            transfer: slide.type === "exercise" && Boolean(slide.transfer)
        });
    } catch (error) {
        // 请求失败: 选择还留着, 可用同一 attempt 重试 (不重复记成绩)。
        if (feedback) {
            feedback.textContent = "提交没发出去, 你选的还留着, 再试一次。";
            feedback.dataset.tone = "error";
        }
        notice(error.message, true);
        return;
    }
    state.progress = packet.progress || state.progress;
    const shown = slideFeedbackText(packet, slide, kind);
    if (feedback) {
        feedback.textContent = shown.text;
        if (shown.tone) feedback.dataset.tone = shown.tone;
        else delete feedback.dataset.tone;
    }
    if (packet.verdict === "correct" || (packet.event && packet.event.correct)) {
        // 判对后才把中性选择换成正确标记; 未判定时不暗示对错。
        if (kind === "mark_points") {
            state.marks = state.selectedPoints.map(c => ({coord: c, mark: "correct"}));
        } else if (kind === "single_move") {
            state.marks = [{coord: state.answer, mark: "correct"}];
        }
        if (courseBoard && state.demoFrame < 0) {
            const material = courseMaterial(slide);
            courseBoard.render((material && material.position) || courseBoard.state,
                {playable: true, markers: state.marks});
        }
    }
    renderThumbs();
    await refreshOutcome();
}

async function requestHint() {
    const state = courseState();
    const slide = courseSlide(state.slideId);
    if (!slide || !state.activityId) return null;
    // 级别由服务端按已下发记录sequential给出, 客户端不自报跳级 (§3.4)。
    const requestId = "hint-" + slide.slide_id + "-" + Date.now() + "-" +
        Math.random().toString(16).slice(2, 6);
    let packet;
    try {
        packet = await api("/activities/" + encodeURIComponent(state.activityId) + "/events", {
            request_id: requestId,
            kind: "hint_requested",
            slide_id: slide.slide_id,
            hint_level: state.hintLevel
        });
    } catch (error) {
        notice(error.message, true);
        return null;
    }
    state.hintLevel = Number(packet.hint_level ?? packet.hint?.level ?? state.hintLevel);
    const feedback = $("slide-feedback");
    if (feedback) {
        if (packet.hint && packet.hint.hint) {
            feedback.textContent = "提示 " + packet.hint.level + "：" + packet.hint.hint;
            delete feedback.dataset.tone;
        } else {
            feedback.textContent = packet.hint?.exhausted
                ? "提示已经给到这一页的最后一级了。"
                : "这一页没有更多提示了。";
        }
    }
    syncCourseContext();
    return packet;
}

async function markPageViewed() {
    const state = courseState();
    const slide = courseSlide(state.slideId);
    if (!slide || !state.activityId) return;
    // 稳定 request_id: 同一 enrollment 同一页只记一次浏览 (渲染不重复推进)。
    await api("/activities/" + encodeURIComponent(state.activityId) + "/events", {
        request_id: "view-" + (state.enrollment?.enrollment_id || "x") + "-" + slide.slide_id,
        kind: "page_viewed",
        slide_id: slide.slide_id
    }).catch(() => {});
}

/* 手动标记/撤销本课已学完: 服务端只翻 enrollment.progress 的标记位,
 * 不写学习事件, outcome 通过判定与教练的掌握证据不受影响。 */
async function setCourseLearned(learned) {
    const state = courseState();
    if (!state.enrollment) return;
    const packet = await api("/enrollments/" +
        encodeURIComponent(state.enrollment.enrollment_id) + "/complete",
        learned ? {} : {learned: false});
    state.progress = packet.progress;
    state.outcome = packet.outcome;
    renderOutcome();
    renderThumbs();
    renderCourseHeader();
    notice(learned
        ? "已标记本课学完 (进度按全页计)。还没达到通过条件时, 它仍只是已学习, 不是已通过。"
        : "已撤销已学完标记, 进度恢复按实际浏览/作答记录计算。");
}

async function refreshOutcome() {
    const state = courseState();
    if (!state.enrollment) return;
    const packet = await api("/enrollments/" + encodeURIComponent(state.enrollment.enrollment_id));
    state.progress = packet.progress;
    state.outcome = packet.outcome;
    renderOutcome();
    renderThumbs();
}

function renderOutcome() {
    const box = $("learn-outcome");
    if (!box) return;
    const state = courseState();
    const outcome = state.outcome;
    if (!outcome) {
        box.replaceChildren(node("p", "还没有学习记录。", "empty"));
        return;
    }
    const list = node("div", null, "outcome-list");
    list.append(node("p", outcome.passed ? "已达到这一课的通过条件。" : "还没达到通过条件。",
        "outcome-head" + (outcome.passed ? " ok" : "")));
    for (const item of outcome.missing || []) list.append(node("p", "· " + item, "muted"));
    if (!outcome.passed && state.enrollment) {
        // 手动标记已学完与通过条件分开: 前者只改页面进度 (含方案步骤完成口径),
        // 后者仍须真实作答证据。已标记时可在此撤销。
        const selfLearned = Boolean(state.progress && state.progress.self_learned);
        if (selfLearned) {
            list.append(node("p", "你已手动标记本课学完 (进度按全页计), 这不等于达到通过条件。", "muted"));
        }
        const markBtn = document.createElement("button");
        markBtn.type = "button";
        markBtn.className = "button secondary compact";
        markBtn.textContent = selfLearned ? "撤销已学完标记" : "标记本课已学完";
        markBtn.onclick = () => setCourseLearned(!selfLearned)
            .catch(error => notice(error.message, true));
        list.append(markBtn);
    }
    if (!outcome.passed && !outcome.transfer_passed && state.enrollment) {
        // 迁移入口放在缺口提示正下方 (此前在证据列表后容易看不见):
        // 课程页没有 transfer 页时, 缺迁移就直接抽一道未见过的新题。
        const transferBtn = document.createElement("button");
        transferBtn.type = "button";
        transferBtn.className = "button primary compact";
        transferBtn.textContent = "练一道迁移题 (未见过的新题)";
        transferBtn.onclick = () => startTransferProblem().catch(error => notice(error.message, true));
        list.append(transferBtn);
    }
    const panel = node("div", null, "transfer-panel");
    panel.id = "transfer-panel";
    panel.hidden = true;
    list.append(panel);
    // 逐条作答证据是后端日志 (enrollment.outcome.evidence, 教练按需读取),
    // 学习页只显示一行汇总: 每页的掌握状态看左侧目录, 明细不铺前端。
    const kinds = new Map();
    for (const item of outcome.evidence || []) {
        kinds.set(item.kind, (kinds.get(item.kind) || 0) + 1);
    }
    const summaryParts = [];
    if (kinds.get("independent_correct")) {
        summaryParts.push("独立做对 " + kinds.get("independent_correct") + " 次");
    }
    if (kinds.get("hint_completed")) {
        summaryParts.push("提示后完成 " + kinds.get("hint_completed") + " 次");
    }
    if (kinds.get("transfer_correct")) {
        summaryParts.push("迁移做对 " + kinds.get("transfer_correct") + " 次");
    }
    if (kinds.get("retry")) summaryParts.push("重试 " + kinds.get("retry") + " 次");
    if (summaryParts.length) {
        list.append(node("p", summaryParts.join(" · "), "muted"));
    }
    box.replaceChildren(list);
}

function transferBackButton() {
    const back = document.createElement("button");
    back.type = "button";
    back.className = "button secondary compact";
    back.textContent = "返回本页棋形";
    back.onclick = () => {
        const state = courseState();
        state.transferProblem = null;
        state.transferAnswer = "";
        renderSlide();
    };
    return back;
}

async function startTransferProblem() {
    const state = courseState();
    if (!state.enrollment) return;
    const panel = $("transfer-panel");
    if (!panel) return;
    panel.hidden = false;
    panel.replaceChildren(node("p", "正在抽一道没做过的新题…", "muted"));
    const packet = await api("/enrollments/" +
        encodeURIComponent(state.enrollment.enrollment_id) + "/transfer-problem", {});
    state.transferProblem = packet;
    state.transferAnswer = "";
    const levelNote = packet.level_restricted === false
        ? "（没找到与本课同等级的题，这道难度已放宽）" : "";
    const meta = [packet.topic, packet.rank, packet.size ? packet.size + " 路" : ""]
        .filter(Boolean).join(" · ");
    panel.replaceChildren(
        node("p", "迁移题" + (meta ? " · " + meta : "") +
            (packet.question ? "：" + packet.question : ""), "transfer-question"),
        node("p", "在棋盘上点一个落点, 然后提交。答错这道题会计为做过, 需要换一道新题。" + levelNote, "muted"));
    const submit = document.createElement("button");
    submit.type = "button";
    submit.className = "button compact";
    submit.textContent = "提交迁移题答案";
    submit.onclick = () => submitTransferProblem().catch(error => notice(error.message, true));
    panel.append(submit, transferBackButton());
    // 迁移题覆盖本页棋盘时必须有标识: 任务条改成迁移提示 (返回后由 renderSlide 恢复)。
    const task = $("slide-task");
    if (task) {
        task.textContent = "迁移练习（与本页棋形无关）" +
            (meta ? " · " + meta : "") + " — 做完点「返回本页棋形」回到本页。";
    }
    if (typeof courseBoard !== "undefined" && courseBoard) {
        courseBoard.render(packet.position || {size: packet.size || 19, board: []},
            {playable: true, markers: []});
    }
}

async function submitTransferProblem() {
    const state = courseState();
    const problem = state.transferProblem;
    if (!problem || !state.enrollment) return;
    const move = (state.transferAnswer || "").trim();
    if (!move) {
        notice("先在棋盘上点一个落点, 或者点选坐标。", true);
        return;
    }
    const packet = await api("/enrollments/" +
        encodeURIComponent(state.enrollment.enrollment_id) + "/transfer-grade", {
        problem_id: problem.problem_id, move,
        request_id: "transfer-" + Date.now(), hint_level: 0});
    if (packet.correct) {
        state.transferProblem = null;
        if (packet.outcome) state.outcome = packet.outcome;
        renderOutcome();
        renderSlide();
        notice("迁移题做对了。", false);
        return;
    }
    state.transferProblem = null;
    const panel = $("transfer-panel");
    if (panel) {
        panel.replaceChildren(
            node("p", "还不对。这道题已经记为做过, 不能再算未见迁移, 换一道新题再试。",
                "muted tone-error"));
        const again = document.createElement("button");
        again.type = "button";
        again.className = "button secondary compact";
        again.textContent = "换一道未见的新题";
        again.onclick = () => startTransferProblem().catch(error => notice(error.message, true));
        panel.append(again, transferBackButton());
    }
}

function evidenceName(kind) {
    return {independent_correct: "独立做对", transfer_correct: "迁移题做对",
        transfer_hint_completed: "迁移题 (用了提示)", hint_completed: "提示后完成",
        retry: "重试", skipped: "跳过"}[kind] || kind;
}

/* ------------------------------------------------------------ 路由 */

function courseRoute(route) {
    const state = courseState();
    const name = route.name;
    const rest = route.rest;
    if (name === "courses" && !rest.length) {
        loadCourses().catch(error => notice(error.message, true));
        restoreGeneration().catch(() => {});
        return;
    }
    if (name === "courses" && rest.length) {
        openCourse(decodeURIComponent(rest[0]), rest[1] ? Number(rest[1]) : undefined)
            .catch(error => notice(error.message, true));
        return;
    }
    if (name === "learn" && rest.length) {
        const enrollmentId = decodeURIComponent(rest[0]);
        const slideId = rest[1] ? decodeURIComponent(rest[1]) : "";
        loadEnrollment(enrollmentId, slideId).catch(error => notice(error.message, true));
        return;
    }
    state.course = null;
}
