/* 教练侧栏: 会话路由、流式事件、上下文标签 (§15)。
 *
 * 同一套侧栏可以在课程页、习题页、对局页和复盘页复用:
 * 用 coachBind("learn") 之类的前缀绑定各自的元素, 之后 coachResolve /
 * coachSend / coachStream 都是按前缀工作的。
 */

const coachPanel = {
    prefix: "",
    thread: null,
    context: {},
    label: "",
    kind: "course",
    runId: "",
    stream: null,
    cursor: 0,
    sending: false,
    // AgentTask 跟随 (UI0 §6): 以 Task 为订阅单位, 不只跟第一个 Run。
    taskId: "",
    taskRevision: null,
    taskRevisions: {},
    taskTimer: null,
    subscribedRunId: "",
    subscribedThread: "",
    // 取消请求已发出但任务还没到终态: 卡片按钮保持「取消中…」禁用。
    cancellingTasks: {},
    // 已看到终态的任务不再接受迟到的活动快照; 已结束的 Run 不再重新订阅。
    terminalTasks: {},
    finishedRuns: {},
    queue: [],
    busyMode: "auto",
    // 多会话 (§6.4): sessionKey 为当前 Thread ID 或 "new"; viewSeq 递增使
    // 迟到的历史响应不能重绘新详情; clientKey/token 保证首发幂等。
    sessionKey: "",
    viewSeq: 0,
    clientKey: "",
    pendingRequestId: "",
    pendingText: "",
    hasMore: false,
    firstSeq: 0,
    latestSeq: 0,
    historyLoadedFor: ""
};

/* 每视图一份面板状态快照 (main-coach §6.1/MC-12): 主教练工作区 ("ws") 与课程
 * 侧栏 ("learn") 在同一页面交替时互不清空对方的 Thread、Task 跟随与排队问题。
 * 全局 coachPanel 始终是当前绑定视图的状态 (course.js 直接读写
 * coachPanel.context 等字段, 对外接口不变); coachBind 切换时先存档当前
 * 视图, 再恢复目标视图的存档。流式订阅在切走时停掉, 回来后由 Task 跟随
 * 与历史重载接续, 不假装还在订阅。 */
const coachPanels = {};
// 任务详情请求代次: 只有最新一次请求的响应可以写面板, 防止慢响应覆盖新卡。
let coachTaskRequestSeq = 0;

function coachSnapshot() {
    const input = typeof coachEl === "function" ? coachEl("coach-question") : null;
    const threadEl = typeof coachEl === "function" ? coachEl("coach-thread") : null;
    return {
        thread: coachPanel.thread, context: coachPanel.context, label: coachPanel.label,
        kind: coachPanel.kind, runId: coachPanel.runId, cursor: coachPanel.cursor,
        taskId: coachPanel.taskId, taskRevision: coachPanel.taskRevision,
        taskRevisions: {...(coachPanel.taskRevisions || {})},
        subscribedRunId: coachPanel.subscribedRunId,
        subscribedThread: coachPanel.subscribedThread || "",
        cancellingTasks: {...(coachPanel.cancellingTasks || {})},
        terminalTasks: {...(coachPanel.terminalTasks || {})},
        finishedRuns: {...(coachPanel.finishedRuns || {})},
        queue: [...coachPanel.queue],
        busyMode: coachPanel.busyMode, activityId: coachPanel.activityId || "",
        sessionKey: coachPanel.sessionKey || "", clientKey: coachPanel.clientKey || "",
        pendingRequestId: coachPanel.pendingRequestId || "",
        pendingText: coachPanel.pendingText || "",
        draftText: input ? (input.value || "") : "",
        scrollTop: threadEl ? (threadEl.scrollTop || 0) : 0,
        hasMore: Boolean(coachPanel.hasMore), firstSeq: coachPanel.firstSeq || 0,
        latestSeq: coachPanel.latestSeq || 0,
        historyLoadedFor: coachPanel.historyLoadedFor || ""
    };
}

function coachRestore(saved) {
    coachPanel.thread = null;
    coachPanel.context = {};
    coachPanel.label = "";
    coachPanel.kind = "course";
    coachPanel.runId = "";
    coachPanel.cursor = 0;
    coachPanel.taskId = "";
    coachPanel.taskRevision = null;
    coachPanel.taskRevisions = {};
    coachPanel.subscribedRunId = "";
    coachPanel.subscribedThread = "";
    coachPanel.cancellingTasks = {};
    coachPanel.terminalTasks = {};
    coachPanel.finishedRuns = {};
    coachPanel.queue = [];
    coachPanel.busyMode = "auto";
    coachPanel.activityId = "";
    coachPanel.sessionKey = "";
    coachPanel.clientKey = "";
    coachPanel.pendingRequestId = "";
    coachPanel.pendingText = "";
    coachPanel.hasMore = false;
    coachPanel.firstSeq = 0;
    coachPanel.latestSeq = 0;
    coachPanel.historyLoadedFor = "";
    coachPanel.draftText = "";
    coachPanel.scrollTop = undefined;
    coachPanel.sending = false;
    coachPanel.stream = null;
    coachPanel.poll = null;
    coachPanel.taskTimer = null;
    if (saved) Object.assign(coachPanel, saved);
}

/* 当前会话状态按 (视图, Thread) 存档 (§6.4): 切换会话先存旧档, 再恢复新档;
 * 草稿/附件引用/队列/任务跟随/阅读位置互不串扰。key 为 thread_id 或 "new"。 */
function coachSaveCurrent() {
    if (!coachPanel.prefix) return;
    const key = coachPanel.sessionKey || coachPanel.thread?.thread_id || "__current";
    const box = coachPanels[coachPanel.prefix] || (coachPanels[coachPanel.prefix] = {});
    box[key] = coachSnapshot();
    box.__current = key;
}

function coachId(prefix, name) {
    return prefix + "-" + name;
}

function coachEl(name) {
    return $(coachId(coachPanel.prefix, name));
}

/* 当前面板的 Thread 标识: 任务详情/Run 订阅都必须同时匹配它, 同一 Run
 * 出现在另一条 Thread 时不算已订阅。 */
function coachThreadKey() {
    return coachPanel.thread?.thread_id || coachPanel.sessionKey || "";
}

function coachIsTerminalTaskStatus(status) {
    return ["succeeded", "failed", "cancelled"].includes(status);
}

/* 任务详情里的 runs 能说明当前 Run 是否仍在跑; 缺字段时按任务状态兜底,
 * 但已在本页看到 run.finished 的 Run 永不重新订阅。 */
function coachRunLooksActive(detail, runId) {
    if (!runId || (coachPanel.finishedRuns || {})[runId]) return false;
    const rows = (detail && detail.runs) || [];
    const row = rows.find(item => item && item.run_id === runId);
    if (!row) return true;
    return ["queued", "running", "starting", "created"].includes(row.status || "");
}

/* 绑定侧栏元素: prefix 例如 "learn" (课程侧栏) 或 "ws" (主教练工作区);
 * kind 是 resolve 的入口种类 ("course" 默认, 主教练用 "general")。 */
function coachBind(prefix, kind, threadId) {
    const samePrefix = coachPanel.prefix === prefix;
    const wantKey = threadId || "";
    const currentKey = coachPanel.sessionKey
        || coachPanel.thread?.thread_id || "";
    if (coachPanel.prefix && (!samePrefix || (wantKey && wantKey !== currentKey))) {
        coachSaveCurrent();
    }
    coachStopStream();
    coachStopWatch();
    coachPanel.viewSeq = (coachPanel.viewSeq || 0) + 1;
    coachTaskRequestSeq += 1;   // 旧视图的在途任务详情响应作废
    let saved = null;
    if (!samePrefix) {
        const box = coachPanels[prefix] || {};
        saved = box[wantKey || box.__current || "__current"] || null;
        if (!wantKey && box.__current && box[box.__current]) saved = box[box.__current];
    } else if (wantKey && wantKey !== currentKey) {
        const box = coachPanels[prefix] || {};
        saved = box[wantKey] || null;
    }
    coachRestore(saved);
    coachPanel.prefix = prefix;
    if (kind) coachPanel.kind = kind;
    if (wantKey) coachPanel.sessionKey = wantKey;
    else if (!coachPanel.sessionKey) coachPanel.sessionKey = "";
    const resumeTask = saved && saved.taskId ? saved.taskId : "";
    const form = coachEl("coach-form");
    const input = coachEl("coach-question");
    const send = coachEl("coach-send");
    const thread = coachEl("coach-thread");
    if (input && saved) input.value = saved.draftText || "";
    if (prefix === "ws") {
        for (const id of ["task-card", "new-progress", "busy-mode", "busy-mode-help", "stop-generation"]) {
            const el = coachEl(id);
            if (el) el.hidden = true;
        }
    }
    if (thread) thread.replaceChildren(node("p", "问一句开始。", "empty"));
    if (labelEl()) labelEl().textContent = "";
    coachEnsureChrome();
    if (form && !form.dataset.bound) {
        form.dataset.bound = "1";
        form.onsubmit = event => {
            event.preventDefault();
            const text = (input?.value || "").trim();
            if (!text) {
                notice("请先输入想问教练的问题，再点发送。", true);
                input?.focus();
                return;
            }
            if (input) input.value = "";
            coachBusyOrSend(text).catch(error => notice(error.message, true));
        };
    }
    if (send && !send.dataset.bound) {
        send.dataset.bound = "1";
        send.onclick = () => {
            const text = (input?.value || "").trim();
            if (!text) {
                notice("请先输入想问教练的问题，再点发送。", true);
                input?.focus();
                return;
            }
            if (input) input.value = "";
            coachBusyOrSend(text).catch(error => notice(error.message, true));
        };
    }
    // 切回曾跟随任务的视图: 恢复任务轮询 (草稿/队列在存档里保留)。
    if (resumeTask) coachWatchTask();
}

/* 各入口共用的侧栏chrome (引用标签/任务卡/新进展/忙时模式选择): 缺失时动态补齐。 */
function coachEnsureChrome() {
    const thread = coachEl("coach-thread");
    if (!thread || !thread.parentElement) return;
    if (!$(coachId(coachPanel.prefix, "context-chips"))) {
        const chips = node("div", null, "context-chips");
        chips.id = coachId(coachPanel.prefix, "context-chips");
        thread.parentElement.insertBefore(chips, thread);
    }
    if (!$(coachId(coachPanel.prefix, "task-card"))) {
        const card = node("div", null, "task-card");
        card.id = coachId(coachPanel.prefix, "task-card");
        card.hidden = true;
        thread.parentElement.insertBefore(card, thread);
    }
    const form = coachEl("coach-form");
    if (form && !$(coachId(coachPanel.prefix, "busy-mode"))) {
        const select = document.createElement("select");
        select.id = coachId(coachPanel.prefix, "busy-mode");
        select.className = "busy-mode-select";
        select.setAttribute("aria-label", "运行时输入的作用");
        select.hidden = true;
        for (const [value, text] of [["auto", "自动判断这句话的作用"],
                                     ["supplement", "补充当前任务"],
                                     ["question", "问教练 (当前任务结束后发送)"],
                                     ["status", "只查进度"]]) {
            const opt = document.createElement("option");
            opt.value = value;
            opt.textContent = text;
            select.append(opt);
        }
        select.onchange = () => { coachPanel.busyMode = select.value; };
        form.insertBefore(select, form.firstChild);
        if (!$(coachId(coachPanel.prefix, "busy-mode-help"))) {
            const help = node("p",
                "教练正在生成时这句话先不直接发送：「自动判断」由教练按内容决定用途；"
                + "「补充当前任务」把话加进正在做的任务；「问教练」等当前任务结束后再作为新问题发送；"
                + "「只查进度」只问现在做到哪一步，不改变任务。", "muted busy-mode-help");
            help.id = coachId(coachPanel.prefix, "busy-mode-help");
            help.hidden = true;
            form.insertBefore(help, select.nextSibling);
        }
    }
    if (form && !$(coachId(coachPanel.prefix, "stop-generation"))) {
        const stop = node("button", "停止生成", "button secondary compact danger");
        stop.type = "button";
        stop.id = coachId(coachPanel.prefix, "stop-generation");
        stop.hidden = true;
        stop.title = "停止当前正在生成的回复（已生成的内容会保留到停止为止）";
        stop.onclick = async () => {
            stop.disabled = true;
            stop.textContent = "正在停止…";
            let restore = false;
            try {
                if (coachPanel.taskId) {
                    await api("/coach/tasks/" + encodeURIComponent(coachPanel.taskId) + "/cancel", {});
                } else if (coachPanel.runId) {
                    await api("/coach/runs/" + encodeURIComponent(coachPanel.runId) + "/cancel", {});
                } else {
                    restore = true;
                    notice("当前没有正在生成的回复可停止。", true);
                    return;
                }
                notice("已请求停止生成。");
            } catch (error) {
                restore = true;
                notice(error.message, true);
            } finally {
                // 成功时保持禁用, 直到 run/task 到终态 (run.finished / 任务卡终态);
                // 只有请求失败才恢复可点, 让用户可以重试。
                if (restore) {
                    stop.disabled = false;
                    stop.textContent = "停止生成";
                }
            }
        };
        form.append(stop);
    }
    if (thread && !$(coachId(coachPanel.prefix, "earlier"))) {
        const earlier = node("button", "加载更早消息", "button secondary compact");
        earlier.type = "button";
        earlier.id = coachId(coachPanel.prefix, "earlier");
        earlier.hidden = true;
        earlier.onclick = () => coachLoadOlder().catch(e => notice(e.message, true));
        thread.parentElement.insertBefore(earlier, thread);
    }
    if (thread && !$(coachId(coachPanel.prefix, "new-progress"))) {
        const jump = node("button", "有新进展 ↓", "button secondary compact new-progress");
        jump.type = "button";
        jump.id = coachId(coachPanel.prefix, "new-progress");
        jump.hidden = true;
        jump.onclick = () => { coachScroll(true); jump.hidden = true; };
        thread.parentElement.insertBefore(jump, thread);
    }
}

function coachBusySelect() {
    return $(coachId(coachPanel.prefix, "busy-mode"));
}

function coachSetBusyVisible(visible) {
    const select = coachBusySelect();
    if (select) select.hidden = !visible;
    const help = $(coachId(coachPanel.prefix, "busy-mode-help"));
    if (help) help.hidden = !visible;
    const stop = $(coachId(coachPanel.prefix, "stop-generation"));
    if (stop) {
        stop.hidden = !visible;
        if (visible) {
            // 新 Run 开始/续跑时才恢复可点; 取消请求发出后保持禁用直到终态。
            stop.disabled = false;
            stop.textContent = "停止生成";
        }
    }
}

/* 发送入口: 空闲直接发; 忙碌按所选作用分流 (补充任务/排队问教练/只查进度), 不再一律当查进度。 */
async function coachBusyOrSend(text) {
    if (!coachPanel.sending) {
        await coachSend(text);
        return;
    }
    const mode = coachPanel.busyMode || "auto";
    let action = mode;
    if (mode === "auto") {
        if (/进度|到哪了|好了吗|完成了吗|状态/.test(text)) action = "status";
        else if (/为什么|怎么|如何|吗[？?]?$|[？?]$/.test(text)) action = "question";
        else action = coachPanel.taskId ? "supplement" : "question";
    }
    if (action === "status") {
        await coachAskStatus(text);
    } else if (action === "supplement" && coachPanel.taskId) {
        await coachTaskSupplement(text);
    } else {
        coachQueueQuestion(text);
    }
}

function coachQueueQuestion(text) {
    coachAppend(text, true);
    const bubble = coachAppend("", false);
    if (bubble) bubble.textContent = "已排队: 当前任务结束后会作为新问题发送。";
    coachPanel.queue.push(text);
}

function labelEl() {
    return coachEl("context-label");
}

/* 恢复或创建当前讨论对象的会话, 并把已存的会话内容渲染出来
 * (以前切页回来侧栏一片空白, 之前的问答在界面上看不见)。 */
async function coachResolve(context, kind, threadId) {
    const seq = coachPanel.viewSeq || 0;
    const packet = await api("/coach/resolve", threadId
        ? {thread_id: threadId}
        : {kind: kind || coachPanel.kind || "course", context_ref: context || {}});
    if (seq !== (coachPanel.viewSeq || 0)) return packet;   // 已切走, 不重绘
    coachPanel.thread = packet.thread;
    coachPanel.sessionKey = packet.thread?.thread_id || coachPanel.sessionKey || "";
    coachPanel.context = packet.context || {};
    coachPanel.label = packet.label || "";
    const label = labelEl();
    if (label) {
        label.textContent = coachPanel.label;
        label.hidden = !coachPanel.label;
    }
    if (packet.thread && packet.thread.thread_id) {
        await coachLoadHistory(packet.thread.thread_id).catch(() => {});
    }
    return packet;
}

/* 显式打开一条会话 (§6.4): 按 ID 绑定, 不改全局默认; 迟到响应由 viewSeq 丢弃。 */
async function coachOpenThread(threadId) {
    coachBind("ws", "general", threadId);
    const seq = coachPanel.viewSeq;
    const input = coachEl("coach-question");
    if (input) input.value = coachPanel.draftText || "";
    const priorContext = {...coachPanel.context};
    const packet = await coachResolve(priorContext, "general", threadId);
    if (seq !== coachPanel.viewSeq) return packet;
    coachPanel.context = {...priorContext, ...(packet.context || {})};
    const threadEl = coachEl("coach-thread");
    if (threadEl && coachPanel.historyLoadedFor === threadId
            && typeof coachPanel.scrollTop === "number") {
        threadEl.scrollTop = coachPanel.scrollTop || 0;
    }
    return packet;
}

/* 新会话草稿态: 尚未建 Thread, 首发时才用 clientKey 幂等创建 (§6.4)。 */
function coachNewSession() {
    coachBind("ws", "general", "new");
    coachPanel.sessionKey = "new";
    coachPanel.thread = null;
    coachPanel.historyLoadedFor = "";
    if (!coachPanel.clientKey) {
        coachPanel.clientKey = "ck-" + Date.now() + "-" +
            Math.random().toString(16).slice(2, 10);
    }
    const input = coachEl("coach-question");
    if (input) input.value = coachPanel.draftText || "";
    const threadEl = coachEl("coach-thread");
    if (threadEl) threadEl.replaceChildren(node("p", "新会话。说一句你想学什么即可。", "empty"));
    const card = $(coachId(coachPanel.prefix, "task-card"));
    if (card) card.hidden = true;
    return coachPanel.clientKey;
}

async function coachMarkRead(threadId) {
    const id = threadId || coachPanel.thread?.thread_id || "";
    if (!id) return null;
    try {
        return await api("/coach/threads/" + encodeURIComponent(id) + "/read", {});
    } catch (error) {
        return null;
    }
}

function coachScroll(force) {
    const thread = coachEl("coach-thread");
    if (!thread) return;
    // 用户已上翻历史时不强制滚回底部, 改为显示"有新进展"入口 (§2/UX-19)。
    const nearBottom = thread.scrollHeight - thread.scrollTop - thread.clientHeight < 90;
    if (force || nearBottom) {
        thread.scrollTop = thread.scrollHeight;
        const jump = $(coachId(coachPanel.prefix, "new-progress"));
        if (jump) jump.hidden = true;
    } else {
        const jump = $(coachId(coachPanel.prefix, "new-progress"));
        if (jump) jump.hidden = false;
    }
}

/* 一轮助手回复下方的步骤区 (状态行 + 思考/工具/旁白步骤), 没有内容时收着。 */
function coachShowSteps(bubble) {
    if (bubble && bubble._steps) bubble._steps.hidden = false;
}

function coachSetStatus(bubble, text) {
    if (!bubble || !bubble._status) return;
    bubble._status.textContent = text || "";
    if (bubble._summary) bubble._summary.textContent = text && !text.startsWith("输入 ")
        ? text : "查看执行记录";
    if (text) coachShowSteps(bubble);
}

function coachFinishAnswer(bubble) {
    if (!bubble._summary) return;
    const tools = bubble._toolSteps || [];
    const failed = tools.filter(el => el.dataset.state === "failed").length;
    bubble._summary.textContent = (tools.length ? "工具调用 " + tools.length + " 次" : "执行记录")
        + (failed ? " · " + failed + " 次未完成" : "");
    const answer = bubble.textContent || "";
    if (answer.trim() && typeof markdownNodes === "function") {
        bubble.replaceChildren(...markdownNodes(answer));
    }
}

/* 中间旁白 (调用工具前那句话) 变成一条步骤, 不混进最终回答的气泡。 */
function coachStepText(bubble, text) {
    if (!bubble || !bubble._steps || !text || !text.trim()) return;
    coachShowSteps(bubble);
    bubble._steps.append(node("p", text.trim(), "coach-step coach-step-text"));
}

function coachToolStep(bubble, name, operationId) {
    if (!bubble || !bubble._steps) return null;
    coachShowSteps(bubble);
    const el = node("p", "调用工具 " + name + "…", "coach-step");
    el.dataset.state = "running";
    bubble._steps.append(el);
    if (operationId) (bubble._runningTools || (bubble._runningTools = {}))[operationId] = el;
    (bubble._toolSteps || (bubble._toolSteps = [])).push(el);
    return el;
}

function coachFlushBubble(bubble) {
    const text = (bubble.textContent || "").trim();
    if (text) {
        coachStepText(bubble, text);
        bubble.textContent = "";
    }
}

/* 思维链: 同一轮的所有推理段收在一个可折叠块里, 标题按段计数 (与常见 harness
 * 的「使用了 N 个 思考」一致)。加密推理/无明文推理的说明段淡化显示。 */
function coachThoughts(bubble) {
    if (!bubble || !bubble._steps) return null;
    if (!bubble._thoughts) {
        coachShowSteps(bubble);
        const box = node("details", null, "coach-thoughts");
        const summary = node("summary", "使用了 1 个 思考");
        box.append(summary);
        bubble._steps.append(box);
        bubble._thoughts = {box, summary, count: 0};
    }
    return bubble._thoughts;
}

function coachReasoning(bubble, content, note) {
    if (!bubble || !bubble._steps || !content) return;
    const thoughts = coachThoughts(bubble);
    if (!thoughts) return;
    thoughts.count += 1;
    thoughts.summary.textContent = "使用了 " + thoughts.count + " 个 思考";
    thoughts.box.append(node("p", content, "coach-thought" + (note ? " muted" : "")));
}

function coachToolName(call) {
    if (!call || typeof call !== "object") return "工具";
    return (call.function && call.function.name) || call.name || call.tool || "工具";
}

/* 运行用量脚注: 输入/输出与缓存命中率 (缓存遥测此前只存在于生成报告里)。 */
function coachMetaText(usage) {
    if (!usage) return "";
    const parts = [];
    if (typeof usage.input === "number" && usage.input) {
        parts.push("输入 " + usage.input.toLocaleString());
    }
    if (typeof usage.output === "number" && usage.output) {
        parts.push("输出 " + usage.output.toLocaleString());
    }
    if (typeof usage.cache_hit_rate === "number") {
        parts.push("缓存命中 " + Math.round(usage.cache_hit_rate * 1000) / 10 + "%");
    }
    return parts.join(" · ");
}

/* 按运行分组渲染历史消息: 用户气泡、助手旁白与工具步骤、最终回答在同一轮里。 */
function coachRenderMessages(messages, runs) {
    const thread = coachEl("coach-thread");
    if (!thread) return;
    thread.replaceChildren();
    const runsById = {};
    for (const run of runs || []) runsById[run.run_id] = run;
    // 工具结果信封带 status (ok/error/incomplete/…): 历史重建按它显示, 失败不冒充成功 (UX-20)。
    const toolResults = {};
    const toolQueue = [];
    for (const item of messages) {
        if (item.role !== "tool") continue;
        let parsed = null;
        try { parsed = JSON.parse(item.content || "{}"); } catch (error) { parsed = null; }
        toolQueue.push(parsed);
        if (item.tool_call_id) toolResults[item.tool_call_id] = parsed;
    }
    let toolQueueAt = 0;
    let i = 0;
    while (i < messages.length) {
        const message = messages[i];
        if (message.role === "user") {
            coachAppend(message.content || "", true);
            i += 1;
            if (coachPanel.prefix === "ws" && runsById[message.run_id]?.status === "failed"
                    && (!messages[i] || messages[i].role === "user")) {
                thread.append(node("p", "这次请求未完成。可以修改提问后重新发送。", "muted"));
            }
            continue;
        }
        if (message.role !== "assistant") { i += 1; continue; }
        const bubble = coachAppend("", false);
        if (!bubble) { i += 1; continue; }
        const runId = message.run_id;
        while (i < messages.length &&
                (messages[i].role === "assistant" || messages[i].role === "tool") &&
                messages[i].run_id === runId) {
            const item = messages[i];
            if (item.role === "tool") { i += 1; continue; }
            const calls = item.tool_calls || [];
            if (calls.length) {
                coachStepText(bubble, item.content || "");
                for (const call of calls) {
                    const el = coachToolStep(bubble, coachToolName(call), null);
                    if (!el) continue;
                    let result = toolResults[call.id || call.tool_call_id || ""];
                    if (!result && toolQueueAt < toolQueue.length) {
                        result = toolQueue[toolQueueAt];
                    }
                    toolQueueAt += 1;
                    const status = result && (result.status || (result.error ? "error" : "ok"));
                    if (status && status !== "ok") {
                        const why = (result && (result.summary || result.error || result.message)) || status;
                        el.textContent = "工具 " + coachToolName(call) + " 未完成: " + why;
                        el.dataset.state = "failed";
                    } else {
                        el.textContent = "工具 " + coachToolName(call) + " 完成";
                        el.dataset.state = "done";
                    }
                }
            } else {
                bubble.textContent = bubble.textContent
                    ? bubble.textContent + "\n" + (item.content || "")
                    : (item.content || "");
            }
            i += 1;
        }
        const run = runsById[runId];
        // 历史回放: 该轮的思考段来自 run_events, 刷新后仍能看到完整思维链。
        for (const segment of (run && run.reasoning) || []) {
            coachReasoning(bubble, segment.text, segment.note);
        }
        coachSetStatus(bubble, coachMetaText(run && run.usage));
        if (bubble._summary && !bubble.textContent.trim()) {
            const status = run?.status === "failed" ? "请求未完成" : "暂无最终答复";
            bubble.textContent = status + (run?.updated_at ? " · 最后更新于 " + run.updated_at : "");
            bubble.classList.add("muted");
        }
        coachFinishAnswer(bubble);
    }
    coachScroll(true);
}

function coachEarlierButton() {
    return $(coachId(coachPanel.prefix, "earlier"));
}

function coachSyncEarlier() {
    const btn = coachEarlierButton();
    if (btn) btn.hidden = !coachPanel.hasMore;
}

/* 加载历史 (§6.4): 默认最新一窗; opts.beforeSeq 向前一窗并入已渲染列表。
 * viewSeq/Thread 守卫: 切换后迟到的响应直接丢弃, 不重绘新详情。 */
async function coachLoadHistory(threadId, opts) {
    opts = opts || {};
    const seq = coachPanel.viewSeq || 0;
    const suffix = opts.beforeSeq ? "?before_seq=" + encodeURIComponent(opts.beforeSeq) : "";
    const packet = await api("/coach/threads/" + encodeURIComponent(threadId) + suffix);
    if (seq !== (coachPanel.viewSeq || 0)) return packet;
    if (coachPanel.thread && coachPanel.thread.thread_id !== threadId) return packet;
    const thread = coachEl("coach-thread");
    if (!thread) return packet;
    const incoming = packet.messages || [];
    coachPanel.hasMore = Boolean(packet.has_more);
    coachPanel.latestSeq = packet.latest_seq || coachPanel.latestSeq || 0;
    if (opts.beforeSeq) {
        const runsById = {};
        for (const run of coachPanel._historyRuns || []) runsById[run.run_id] = run;
        for (const run of packet.runs || []) runsById[run.run_id] = run;
        coachPanel._historyMessages = [...incoming, ...(coachPanel._historyMessages || [])];
        coachPanel._historyRuns = Object.values(runsById);
        const oldHeight = thread.scrollHeight;
        const oldTop = thread.scrollTop;
        coachRenderMessages(coachPanel._historyMessages, coachPanel._historyRuns);
        thread.scrollTop = oldTop + Math.max(0, thread.scrollHeight - oldHeight);
    } else {
        coachPanel._historyMessages = incoming;
        coachPanel._historyRuns = packet.runs || [];
        coachPanel.historyLoadedFor = threadId;
        coachPanel.firstSeq = packet.first_seq || 0;
        if (!incoming.length) {
            thread.replaceChildren(node("p", "还没有消息。", "empty"));
        } else {
            coachRenderMessages(incoming, packet.runs || []);
        }
        coachScroll(true);
        coachMarkRead(threadId).catch(() => {});
    }
    coachSyncEarlier();
    return packet;
}

async function coachLoadOlder() {
    const threadId = (coachPanel.thread && coachPanel.thread.thread_id)
        || coachPanel.historyLoadedFor || "";
    if (!threadId || !coachPanel.hasMore) return null;
    const first = (coachPanel._historyMessages || [])[0];
    const beforeSeq = first ? first.seq : coachPanel.firstSeq;
    if (!beforeSeq) return null;
    return coachLoadHistory(threadId, {beforeSeq});
}

/* ------------------------------------------------------------ 习题页内置教练
 *
 * 与课程侧栏同用一套面板接口 (前缀 "practice"), 但会话彼此独立: 每道题一份
 * practice-session (会话标识即题目 id), 服务端按资源键各建默认 Thread,
 * 互不串话。切题时先把旧会话存档 (草稿/队列/阅读位置), 再 resolve 新题的
 * 会话并重载其历史; 回到同一题恢复该题会话。同题内选点/判分只更新冻结
 * 上下文 (question_id / 已选点 / 作答状态), 每轮发送时冻结, 服务端据此让
 * 模型用 get_problem + 读盘工具核对当前棋盘。 */
let practiceBoundQuestionId = "";
function practiceStateOf() {
    if (typeof app === "undefined" || !app.question) return "";
    if (app.solution && app.answerFeedback?.id === app.question.id) return "submitted";
    if (app.solution) return "solution_shown";
    if (app.answerFeedback?.id === app.question.id) return "submitted";
    if (app.answerLocked) return "locked_correct";
    return "answering";
}

function practiceAgentContext() {
    const question = (typeof app !== "undefined" && app.question) || null;
    // 会话按题独立: 标识用题目 id (与服务端按 question_id 派生的资源键一致)。
    const out = {practice_session_id: question ? question.id : "local"};
    if (!question) return out;
    out.question_id = question.id;
    const state = practiceStateOf();
    if (state) out.practice_state = state;
    if (app.selection) {
        out.selected_coord = app.selection;
        out.selected_coords = [app.selection];
    }
    return out;
}

function renderPracticeContextChips() {
    const box = $("practice-context-chips");
    const label = $("practice-context-label");
    const question = (typeof app !== "undefined" && app.question) || null;
    if (label) {
        label.textContent = question
            ? (question.topic || "习题") + (app.exerciseNo ? " · 第" + app.exerciseNo + "题" : "")
            : "";
        label.hidden = !question;
    }
    if (!box) return;
    if (!question) {
        box.replaceChildren();
        return;
    }
    const chips = [];
    const stateNames = {answering: "作答中 · 只给提示，不公布答案", submitted: "已提交 · 可复盘答案",
        solution_shown: "已看解答 · 可复盘变化", locked_correct: "已答对 · 可复盘"};
    const stateName = stateNames[practiceStateOf()];
    if (stateName) chips.push({label: stateName});
    if (app.selection) {
        chips.push({label: "已选 " + app.selection, clear: () => {
            app.selection = null;
            if (typeof renderQuestion === "function") renderQuestion();
            else syncPracticeAgentContext();
        }});
    }
    box.replaceChildren(...chips.map(chip => {
        const el = node("span", chip.label, "context-chip");
        if (!chip.clear) return el;
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = "×";
        button.title = "清除已选点";
        button.setAttribute("aria-label", "清除已选点 " + app.selection);
        button.onclick = () => chip.clear();
        el.append(button);
        return el;
    }));
}

function syncPracticeAgentContext() {
    renderPracticeContextChips();
    if (typeof coachPanel === "undefined" || coachPanel.prefix !== "practice") return;
    coachPanel.context = practiceAgentContext();
}

/* 离开当前题的会话、切到另一题前调用: 按题存档当前快照 (草稿/队列/任务
 * 跟随/阅读位置都挂在该题 Thread 的存档下), 停掉流式与任务跟随, 清面板
 * 状态等待 resolve 新题会话。表单绑定与面板 DOM 不动 (仍是 practice 前缀)。 */
function coachSwitchPracticeSession() {
    coachSaveCurrent();
    coachStopStream();
    coachStopWatch();
    coachPanel.viewSeq = (coachPanel.viewSeq || 0) + 1;
    coachRestore(null);
    coachPanel.prefix = "practice";
    coachPanel.kind = "practice";
    coachPanel.sessionKey = "";
    practiceBoundQuestionId = "";
    const thread = coachEl("coach-thread");
    if (thread) thread.replaceChildren(node("p", "问一句开始。", "empty"));
    const label = labelEl();
    if (label) {
        label.textContent = "";
        label.hidden = true;
    }
    const busy = coachBusySelect();
    if (busy) busy.value = coachPanel.busyMode || "auto";
}

/* resolve 当前题的独立会话 (服务端按资源键返回已有或新建默认 Thread,
 * 并载入该题历史); 本页存档里有该题的草稿/队列/阅读位置时一并恢复。 */
async function coachResolvePracticeQuestion(stale) {
    coachPanel.context = practiceAgentContext();
    const packet = await coachResolve({...coachPanel.context});
    if (stale()) return packet;
    practiceBoundQuestionId = app.question.id;
    const threadId = (packet.thread && packet.thread.thread_id)
        || (coachPanel.thread && coachPanel.thread.thread_id) || "";
    const saved = threadId ? (coachPanels["practice"] || {})[threadId] : null;
    if (saved) {
        const input = $("practice-coach-question");
        if (input && saved.draftText) input.value = saved.draftText;
        if (Array.isArray(saved.queue) && saved.queue.length) {
            coachPanel.queue = [...saved.queue];
        }
    }
    coachPanel.context = practiceAgentContext();
    renderPracticeContextChips();
    if (saved && typeof saved.scrollTop === "number") {
        const threadEl = coachEl("coach-thread");
        if (threadEl) threadEl.scrollTop = saved.scrollTop;
    }
    coachFlushQueue();
    return packet;
}

/* 进入某一具体习题时确保面板绑定的是该题自己的会话:
 * - 已在该题会话上: 只同步冻结上下文;
 * - 从别的视图切回且存档恢复的正是该题: 重拉历史补回被绑定清掉的 DOM;
 * - 其余情形 (首次进入 / 切到另一题): 存档旧题后 resolve 本题会话。 */
async function ensurePracticeAgent(request) {
    if (typeof app === "undefined" || !app.question) return null;
    const questionId = app.question.id;
    const stale = () => coachPanel.prefix !== "practice"
        || (request !== undefined && app.questionRequest !== undefined
            && request !== app.questionRequest);
    if (coachPanel.prefix === "practice" && practiceBoundQuestionId === questionId
            && coachPanel.thread) {
        coachPanel.context = practiceAgentContext();
        renderPracticeContextChips();
        return coachPanel.thread;
    }
    if (coachPanel.prefix !== "practice") {
        coachBind("practice", "practice");
        if (coachPanel.thread && practiceBoundQuestionId === questionId) {
            await coachLoadHistory(coachPanel.thread.thread_id).catch(() => {});
            if (stale()) return null;
            coachPanel.context = practiceAgentContext();
            renderPracticeContextChips();
            return coachPanel.thread;
        }
        if (!coachPanel.thread) return coachResolvePracticeQuestion(stale);
        // 绑定恢复了另一题的会话: 落到下方切换流程存档并换题。
    }
    if (coachPanel.thread || practiceBoundQuestionId) {
        coachSwitchPracticeSession();
    }
    return coachResolvePracticeQuestion(stale);
}

/* 只查进度: 读任务/运行当前状态快速回答, 不改目标、不新建工作 Run (§6.1)。 */
async function coachAskStatus(text) {
    coachAppend(text, true);
    const bubble = coachAppend("", false);
    if (coachPanel.taskId) {
        const detail = await api("/coach/tasks/" + encodeURIComponent(coachPanel.taskId));
        const task = detail.task || {};
        if (bubble) {
            bubble.textContent = "当前任务状态: " + (task.status || "运行中") +
                " · 修订 v" + (task.revision ?? coachPanel.taskRevision ?? "?") +
                (detail.completion && !detail.completion.ok
                    ? " · 还缺: " + (detail.completion.missing || []).join("、") : "") +
                "。任务仍在继续, 完成后会在原对话里给出结果。";
            coachSetStatus(bubble, "");
        }
        // 修订号交给任务卡统一做「只前进」校验, 不在这里先写回面板。
        coachRenderTaskCard(detail);
        return;
    }
    if (!coachPanel.runId) {
        if (bubble) bubble.textContent = "当前没有正在运行的任务。";
        return;
    }
    const detail = await api("/coach/runs/" + encodeURIComponent(coachPanel.runId));
    const run = detail.run || {};
    if (bubble) {
        bubble.textContent = "当前状态: " + (run.status || "运行中") +
            (run.error ? " (" + run.error + ")" : "") +
            "。任务仍在继续, 完成后会在原对话里给出结果。";
        coachSetStatus(bubble, "");
    }
}

/* 忙时补充当前任务: 走 task input (expected revision), 服务端写入新 revision 才算生效;
 * 冲突时保留原文提示并刷新修订后重试一次 (§6.1/UX-09)。 */
async function coachTaskSupplement(text) {
    coachAppend(text, true);
    const bubble = coachAppend("", false);
    const post = async revision => api("/coach/tasks/" +
        encodeURIComponent(coachPanel.taskId) + "/input", {
        input: text,
        ...(revision !== null && revision !== undefined
            ? {expected_task_revision: revision} : {}),
        constraints: {instruction: text}
    });
    try {
        let packet = await post(coachPanel.taskRevision);
        coachPanel.taskRevision = packet.task?.revision ?? coachPanel.taskRevision;
        if (bubble) {
            bubble.textContent = "已收到补充, 任务修订 v" + coachPanel.taskRevision +
                " 已生效, 正在按新要求继续。";
            coachSetStatus(bubble, "");
        }
        if (packet.continued_run_id) {
            coachPanel.sending = true;
            coachPanel.subscribedRunId = packet.continued_run_id;
            coachPanel.subscribedThread = coachThreadKey();
            coachPanel.runId = packet.continued_run_id;
            const next = coachAppend("", false);
            coachStream(packet.continued_run_id, next);
        }
        coachRefreshTaskCard().catch(() => {});
    } catch (error) {
        if (/revision|冲突|版本/.test(String(error.message || ""))) {
            const detail = await api("/coach/tasks/" + encodeURIComponent(coachPanel.taskId))
                .catch(() => null);
            if (detail) coachPanel.taskRevision = detail.task?.revision;
            try {
                const packet = await post(coachPanel.taskRevision);
                coachPanel.taskRevision = packet.task?.revision ?? coachPanel.taskRevision;
                if (bubble) {
                    bubble.textContent = "已收到补充 (修订 v" + coachPanel.taskRevision +
                        "), 正在按新要求继续。";
                }
                if (packet.continued_run_id) {
                    coachPanel.sending = true;
                    coachPanel.subscribedRunId = packet.continued_run_id;
                    coachPanel.subscribedThread = coachThreadKey();
                    coachPanel.runId = packet.continued_run_id;
                    coachStream(packet.continued_run_id, coachAppend("", false));
                }
                return;
            } catch (retryError) {
                if (bubble) bubble.textContent =
                    "补充没能写入任务: " + retryError.message + "。原文在上方, 没有丢失。";
                return;
            }
        }
        if (bubble) bubble.textContent = "补充没能写入任务: " + error.message +
            "。当前任务可能已结束, 可以把这句话作为新问题再发一次。";
    }
}

/* 发一条消息: 先冻结上下文快照建 Run, 再订阅事件流; 若本轮绑定了 AgentTask,
 * 以 Task 为单位跟随 (等待子任务/续跑不断线, §6.2/UX-12)。 */
async function coachSend(text) {
    if (coachPanel.sending) return null;
    const seq = coachPanel.viewSeq;
    if (!coachPanel.thread) {
        if (coachPanel.sessionKey === "new") {
            // 首发 (§6.4): 先幂等创建会话再发送; 失败重试复用 clientKey,
            // 只会得到同一条会话与同一条首发消息。
            if (!coachPanel.clientKey) {
                coachPanel.clientKey = "ck-" + Date.now() + "-" +
                    Math.random().toString(16).slice(2, 10);
            }
            coachPanel.sending = true;
            let created;
            try {
                created = await api("/coach/threads", {client_key: coachPanel.clientKey});
            } finally {
                if (seq === coachPanel.viewSeq) coachPanel.sending = false;
            }
            if (seq !== coachPanel.viewSeq) {
                const saved = coachPanels.ws?.new;
                if (saved && !saved.draftText) saved.draftText = text;
                return null;
            }
            coachPanel.thread = created.thread;
            coachPanel.sessionKey = created.thread.thread_id;
            coachPanel.clientKey = "";
            const box = coachPanels[coachPanel.prefix];
            if (box) {
                delete box.new;
                box.__current = created.thread.thread_id;
            }
            if (typeof onCoachThreadCreated === "function") {
                onCoachThreadCreated(created.thread, text);
            }
        } else {
            await coachResolve(coachPanel.context || {});
        }
    }
    if (seq !== coachPanel.viewSeq) return null;
    const thread = coachPanel.thread;
    coachAppend(text, true);
    const bubble = coachAppend("", false);
    coachPanel.sending = true;
    coachSetBusyVisible(true);
    // 失败重试同一句复用同一 request_id, 服务端只建一个 Run (§6.4)。
    if (coachPanel.pendingText !== text || !coachPanel.pendingRequestId) {
        coachPanel.pendingRequestId = "req-" + Date.now() + "-" +
            Math.random().toString(16).slice(2, 8);
        coachPanel.pendingText = text;
    }
    const requestId = coachPanel.pendingRequestId;
    // 发送时冻结来源: 深拷贝此刻上下文, 之后翻页/落子不改变这条消息的引用 (UX-13)。
    const frozenContext = JSON.parse(JSON.stringify(coachPanel.context || {}));
    try {
        const packet = await api("/coach/runs", {
            request_id: requestId,
            thread_id: thread.thread_id,
            activity_id: coachPanel.activityId || undefined,
            message: text,
            model_config: app.overview?.model_config,
            context_ref: frozenContext
        });
        if (seq !== coachPanel.viewSeq) return packet;
        coachPanel.pendingRequestId = "";
        coachPanel.pendingText = "";
        coachPanel.runId = packet.run_id;
        coachPanel.subscribedRunId = packet.run_id;
        coachPanel.subscribedThread = thread.thread_id || coachPanel.sessionKey || "";
        coachStream(packet.run_id, bubble);
        // 创建响应不带 task_id: 读一次运行详情拿绑定 (显式 task_id 时响应也可能带)。
        const taskId = packet.task_id || packet.agent_task_id || "";
        if (taskId) {
            coachPanel.taskId = taskId;
            coachWatchTask();
        } else {
            const detail = await api("/coach/runs/" + encodeURIComponent(packet.run_id))
                .catch(() => null);
            const bound = detail?.run?.task_id || "";
            if (bound && seq === coachPanel.viewSeq) {
                coachPanel.taskId = bound;
                coachWatchTask();
            }
        }
        return packet;
    } catch (error) {
        if (seq !== coachPanel.viewSeq) return null;
        coachPanel.sending = false;
        coachSetBusyVisible(false);
        bubble.textContent = "发送失败: " + error.message;
        bubble.dataset.tone = "error";
        throw error;
    }
}

function coachFlushQueue() {
    if (coachPanel.sending || !coachPanel.queue.length) return;
    const next = coachPanel.queue.shift();
    coachSend(next).catch(error => notice(error.message, true));
}

/* 任务订阅: 轮询 Task 聚合状态 (JSON 事件接口无 SSE), 续跑出现时切换订阅新 Run。
 * 事件只更新视图, 不触发不可幂等的发布/导航。 */
function coachWatchTask() {
    coachStopWatch();
    if (!coachPanel.taskId) return;
    coachRefreshTaskCard().catch(() => {});
    coachPanel.taskTimer = setInterval(() => {
        coachRefreshTaskCard().catch(() => {});
    }, 1800);
}

function coachStopWatch() {
    if (coachPanel.taskTimer) {
        clearInterval(coachPanel.taskTimer);
        coachPanel.taskTimer = null;
    }
}

async function coachRefreshTaskCard() {
    if (!coachPanel.taskId) return null;
    const requestSeq = ++coachTaskRequestSeq;
    const taskIdAtSend = coachPanel.taskId;
    const threadAtSend = coachThreadKey();
    const detail = await api("/coach/tasks/" + encodeURIComponent(taskIdAtSend));
    // 只接受最新一次请求: 更慢的旧响应不能覆盖较新的终态卡片。
    if (requestSeq !== coachTaskRequestSeq) return detail;
    // 已切会话 (§6.4/MC-26): 迟到结果不写进新会话的面板。
    if (coachPanel.taskId !== taskIdAtSend || coachThreadKey() !== threadAtSend) {
        return detail;
    }
    const task = detail.task || {};
    const terminal = coachIsTerminalTaskStatus(task.status);
    const latched = (coachPanel.terminalTasks || {})[taskIdAtSend] || "";
    // 终态已锁存: 迟到的活动快照不能把任务改回运行中, 也不能重绑旧 Run。
    if (latched && !terminal) {
        coachStopWatch();
        return detail;
    }
    const revision = Number(task.revision);
    const known = Number((coachPanel.taskRevisions || {})[taskIdAtSend]);
    if (!terminal && Number.isFinite(revision) && Number.isFinite(known)
            && revision < known) {
        return detail;   // 任务修订只前进不后退
    }
    coachRenderTaskCard(detail);
    const currentRun = task.current_run_id || "";
    const live = Boolean(coachPanel.stream || coachPanel.poll);
    const sameSubscription = coachPanel.subscribedRunId === currentRun
        && coachPanel.subscribedThread === threadAtSend;
    if (!terminal && currentRun && !(live && sameSubscription)
            && coachRunLooksActive(detail, currentRun)) {
        // 等待结束、续跑 Run 已出现, 或切回本页时同一 Run 仍在跑但订阅已断:
        // 重新打开流/轮询, 用新助手气泡接续 (§6.2/MA09)。
        const bubble = coachAppend("", false);
        coachPanel.subscribedRunId = currentRun;
        coachPanel.subscribedThread = threadAtSend;
        coachPanel.runId = currentRun;
        coachPanel.sending = true;
        coachSetBusyVisible(true);
        coachStream(currentRun, bubble);
    }
    if (terminal) {
        coachStopWatch();
        coachSetBusyVisible(false);
    }
    return detail;
}

function coachTaskStatusName(status) {
    return {queued: "已排队", running: "进行中", waiting_task: "等待子任务",
        waiting_user: "等待你补充信息", succeeded: "已完成", failed: "失败",
        partial: "只完成了一部分", needs_review: "等待处理", cancelled: "已取消"}[status] || status || "";
}

function coachRenderTaskCard(detail) {
    const card = $(coachId(coachPanel.prefix, "task-card"));
    if (!card || !detail || !detail.task) return;
    const task = detail.task;
    const taskId = task.task_id || coachPanel.taskId || "";
    const terminal = coachIsTerminalTaskStatus(task.status);
    const latched = taskId ? (coachPanel.terminalTasks || {})[taskId] : "";
    // 终态锁存: 已取消/失败/完成的任务不接受迟到的活动快照。
    if (latched && !terminal) return;
    coachPanel.taskRevisions = coachPanel.taskRevisions || {};
    const revision = Number(task.revision);
    const known = taskId ? Number(coachPanel.taskRevisions[taskId]) : NaN;
    // 修订号只前进不后退; 旧快照不能把卡片和 expected revision 拉回旧版。
    if (!terminal && Number.isFinite(revision) && Number.isFinite(known)
            && revision < known) {
        return;
    }
    const effectiveRevision = Number.isFinite(revision) && Number.isFinite(known)
        ? Math.max(revision, known) : (Number.isFinite(revision) ? revision : known);
    if (taskId && Number.isFinite(effectiveRevision)) {
        coachPanel.taskRevisions[taskId] = effectiveRevision;
    }
    if (taskId && terminal) {
        coachPanel.terminalTasks[taskId] = task.status;
        delete coachPanel.cancellingTasks[taskId];
    }
    if (Number.isFinite(effectiveRevision)) coachPanel.taskRevision = effectiveRevision;
    else if (task.revision !== undefined) coachPanel.taskRevision = task.revision;
    const shownRevision = Number.isFinite(effectiveRevision)
        ? effectiveRevision : (task.revision ?? "?");
    card.hidden = false;
    const goal = task.goal || (task.contract && task.contract.goal) || "教练任务";
    const head = node("div", null, "task-card-head");
    head.append(node("span", "教练任务 · " + coachTaskStatusName(task.status), ""));
    head.append(node("span", "修订 v" + shownRevision, "muted"));
    card.replaceChildren(head, node("p", goal, "muted"));
    const missing = (detail.completion && detail.completion.missing) || [];
    if (missing.length && !["succeeded"].includes(task.status)) {
        card.append(node("p", "还缺: " + missing.join("、"), "muted"));
    }
    const errorText = String(task.error || "").trim();
    if (errorText && ["failed", "partial", "needs_review"].includes(task.status)) {
        card.append(node("p", "原因: " + errorText, "muted task-error"));
    }
    const latest = (task.findings || []).filter(f => f && f.kind === "user_input").pop();
    if (latest) card.append(node("p", "最新补充: " + String(latest.text || "").slice(0, 80), "muted"));
    const result = task.result || {};
    const published = result.published_course || null;
    const actions = node("div", null, "task-card-actions");
    const active = ["queued", "running", "waiting_task", "waiting_user"].includes(task.status);
    const cancelling = Boolean(taskId && (coachPanel.cancellingTasks || {})[taskId]);
    if (active) {
        const stop = node("button", cancelling ? "取消中…" : "停止",
            "button secondary compact danger");
        stop.type = "button";
        stop.disabled = cancelling;
        stop.onclick = async () => {
            if (taskId && (coachPanel.cancellingTasks || {})[taskId]) return;
            if (taskId) {
                coachPanel.cancellingTasks = coachPanel.cancellingTasks || {};
                coachPanel.cancellingTasks[taskId] = true;
            }
            // 立即重绘: 后续在途刷新返回活动快照时按钮仍是「取消中…」且禁用。
            coachRenderTaskCard(detail);
            let restore = false;
            try {
                await api("/coach/tasks/" +
                    encodeURIComponent(task.task_id || coachPanel.taskId) + "/cancel", {});
                notice("已请求停止, 等任务确认取消。");
            } catch (error) {
                restore = true;
                notice(error.message, true);
            }
            if (restore && taskId) {
                delete coachPanel.cancellingTasks[taskId];
                coachRenderTaskCard(detail);
            }
            coachRefreshTaskCard().catch(() => {});
        };
        actions.append(stop);
    }
    if (["partial", "failed", "needs_review"].includes(task.status)) {
        const resume = node("button", "继续", "button primary compact");
        resume.type = "button";
        resume.onclick = async () => {
            resume.disabled = true;
            const seq = coachPanel.viewSeq || 0;
            const prefix = coachPanel.prefix;
            const threadAtSend = coachThreadKey();
            const stillHere = () => seq === (coachPanel.viewSeq || 0)
                && prefix === coachPanel.prefix && coachThreadKey() === threadAtSend;
            try {
                const packet = await api("/coach/tasks/" +
                    encodeURIComponent(task.task_id) + "/resume", {});
                // 发布期间用户已切面板/会话: 迟到的续跑响应不能写进新视图。
                if (!stillHere()) return;
                if (packet && packet.resumed === false) {
                    // 任务仍在执行: 不新建气泡, 也不重复订阅, 只刷新现有卡片/Run。
                    notice("该任务正在执行中, 无需重复恢复。");
                    coachRefreshTaskCard().catch(() => {});
                    return;
                }
                const runId = (packet && packet.run_id) || "";
                if (!runId) {
                    notice("继续请求没有返回运行 ID, 请刷新任务状态。", true);
                    coachRefreshTaskCard().catch(() => {});
                    return;
                }
                coachPanel.sending = true;
                coachSetBusyVisible(true);
                coachPanel.subscribedRunId = runId;
                coachPanel.subscribedThread = threadAtSend;
                coachPanel.runId = runId;
                coachStream(runId, coachAppend("", false));
                notice("已继续: 新运行 " + runId);
            } catch (error) {
                if (!stillHere()) return;
                notice(error.message, true);
            }
            if (stillHere()) coachRefreshTaskCard().catch(() => {});
        };
        actions.append(resume);
    }
    if (active) {
        const status = node("button", "查进度", "button secondary compact");
        status.type = "button";
        status.onclick = () => coachAskStatus("现在进度怎么样了？").catch(e => notice(e.message, true));
        actions.append(status);
    }
    if (published && published.course_id) {
        const learn = node("button", "开始学习", "button primary compact");
        learn.type = "button";
        learn.onclick = async () => {
            // 直接按发布版本建 Enrollment 进学习页 (主入口与课程页同一课堂状态,
            // §6.2/MC-06); 建不了就退回课程详情页, 不假装已开始。
            try {
                const packet = await api("/enrollments", {
                    course_id: published.course_id,
                    ...(published.version ? {course_version: published.version} : {})
                });
                const enrollment = packet.enrollment;
                const slideId = (packet.activity && packet.activity.payload &&
                    packet.activity.payload.slide_id) || "slide-01";
                location.hash = "#learn/" + encodeURIComponent(enrollment.enrollment_id) +
                    "/" + encodeURIComponent(slideId);
            } catch (error) {
                location.hash = "#courses/" + encodeURIComponent(published.course_id);
            }
        };
        actions.append(learn);
        card.append(node("p", "已发布: " + (published.title || published.course_id) +
            (published.version ? " v" + published.version : ""), "muted"));
    } else if (result.published_training_plan) {
        const plan = result.published_training_plan;
        card.append(node("p", plan.reused ? "沿用当前学习中的课程和题单，已保留原进度。" :
            plan.applied === false ? "调整建议已提交，请在当前学习中查看。" :
            "学习方案已保存。", "muted"));
        const view = node("button", "查看当前学习", "button secondary compact");
        view.type = "button";
        view.onclick = async () => {
            if (coachPanel.prefix !== "ws") {
                location.hash = "#coach";
                return;
            }
            await refreshSharedPlan().catch(() => {});
            const box = document.querySelector(".ws-learning");
            box.open = true;
            box.scrollIntoView({block: "nearest"});
        };
        actions.append(view);
    }
    // 回到来源 (MC-14): 任务的冻结来源引用里有棋谱/课程时, 给出返回位置,
    // 原资源location不变、Bench成绩不因学习受影响。
    const source = task.source_context_ref || {};
    if (source.record_id) {
        const back = node("button", "回到来源棋谱", "button secondary compact");
        back.type = "button";
        back.onclick = () => {
            location.hash = "#records/" + encodeURIComponent(source.record_id);
        };
        actions.append(back);
    } else if (source.enrollment_id) {
        const back = node("button", "回到来源课程", "button secondary compact");
        back.type = "button";
        back.onclick = () => {
            location.hash = "#learn/" + encodeURIComponent(source.enrollment_id) + "/" +
                encodeURIComponent(source.slide_id || "slide-01");
        };
        actions.append(back);
    }
    if (actions.childNodes.length) card.append(actions);
}

/* 追加一条消息气泡。助手轮次在气泡上方带一个步骤区 (状态/思考/工具步骤),
 * 返回内层的 .coach-bubble, 流式内容直接写进去。 */
function coachAppend(text, mine) {
    const thread = coachEl("coach-thread");
    if (!thread) return null;
    const empty = thread.querySelector(".empty");
    if (empty) empty.remove();
    const turn = node("div", null, "coach-turn " + (mine ? "user" : "assistant"));
    const bubble = node("div", mine ? text : "", "coach-bubble");
    if (!mine) {
        const steps = node(coachPanel.prefix === "ws" ? "details" : "div", null, "coach-steps");
        steps.hidden = true;
        if (coachPanel.prefix === "ws") {
            bubble._summary = node("summary", "查看执行记录");
            steps.append(bubble._summary);
        }
        const status = node("p", "教练思考中…", "coach-status muted");
        steps.append(status);
        turn.append(steps);
        bubble._steps = steps;
        bubble._status = status;
        bubble._runningTools = {};
        bubble._toolSteps = [];
    }
    turn.append(bubble);
    thread.append(turn);
    coachScroll(mine);
    return bubble;
}

/* 处理一条运行事件 (SSE 与轮询共用)。返回 true 表示运行已结束。 */
function coachHandleEvent(bubble, event) {
    const payload = event.payload || {};
    if (!bubble) return event.type === "run.finished";
    if (event.type === "run.started") {
        coachSetStatus(bubble, "教练思考中…");
    } else if (event.type === "reasoning.delta") {
        if (payload.content) coachReasoning(bubble, payload.content, payload.note);
        coachSetStatus(bubble, payload.content ? "" : "教练思考中…");
    } else if (event.type === "model.delta") {
        const content = payload.content || "";
        if (content) {
            bubble.textContent = (bubble.textContent || "") + content;
            coachScroll();
        }
    } else if (event.type === "model.completed") {
        const usage = payload || {};
        if (usage.input) {
            coachStepText(bubble, "模型调用 · 输入 " + usage.input +
                (usage.cached_input ? " · 缓存 " + usage.cached_input : ""));
        }
    } else if (event.type === "tool.started") {
        coachFlushBubble(bubble);
        coachToolStep(bubble, payload.tool || "工具", payload.operation_id || null);
        coachSetStatus(bubble, "正在调用 " + (payload.tool || "工具") + "…");
        coachScroll();
    } else if (event.type === "tool.completed") {
        if (payload.plan_change && typeof refreshSharedPlan === "function") {
            refreshSharedPlan().catch(() => {});
        }
        let target = payload.operation_id && bubble._runningTools
            ? bubble._runningTools[payload.operation_id] : null;
        if (!target) {
            target = (bubble._toolSteps || []).slice().reverse()
                .find(el => el.dataset.state === "running") || null;
        }
        if (target) {
            if (payload.ok === false) {
                target.textContent = "工具 " + (payload.tool || "") + " 未完成";
                target.dataset.state = "failed";
            } else {
                target.textContent = "工具 " + (payload.tool || "") + " 完成";
                target.dataset.state = "done";
            }
        }
        coachSetStatus(bubble, bubble.textContent.trim() ? "" : "教练思考中…");
    } else if (event.type === "task.updated") {
        coachSetStatus(bubble, payload.completion_rejected
            ? "完成检查未通过: " + (payload.completion_rejected || []).join("、") + ", 正在补齐…"
            : "任务已更新到最新版本, 继续按新约束执行…");
    } else if (event.type === "task.waiting") {
        // 等待不是结束: 任务卡继续跟随 Task, 续跑出现时接续 (§6.2)。
        const reason = payload.reason || "";
        const question = String(payload.question || "").trim();
        if (reason === "waiting_task") {
            coachSetStatus(bubble, "等待子任务完成, 完成后任务会自动继续…");
        } else if (question) {
            // waiting_user 必须把问题原文给用户看, 不能只说「等待补充信息」。
            coachSetStatus(bubble, "等待你补充信息: " + question);
            coachStepText(bubble, "需要你补充: " + question);
            if (!String(bubble.textContent || "").trim()) {
                bubble.textContent = "需要你补充: " + question;
            }
        } else {
            coachSetStatus(bubble, "等待你补充必要信息…");
        }
        coachPanel.sending = false;
        coachSetBusyVisible(false);
        coachRefreshTaskCard().catch(() => {});
        return true;
    } else if (event.type === "task.replanned") {
        coachStepText(bubble, "已调整做法: 同一调用重复无新结果, 换方法继续。");
    } else if (event.type === "plan.updated") {
        const steps = (payload.plan || []).map(item => item.step || item.title || item).filter(Boolean);
        if (steps.length) coachStepText(bubble, "计划: " + steps.slice(0, 4).join(" → "));
    } else if (event.type === "artifact.patched") {
        coachStepText(bubble, "保存草稿 " + (payload.artifact_id || "") +
            (payload.revision ? " v" + payload.revision : ""));
    } else if (event.type === "validation.completed") {
        coachStepText(bubble, "验证 " + (payload.stage || payload.target_kind || "") +
            " " + (payload.status || "") +
            (payload.issues !== undefined ? " · 问题 " + payload.issues : ""));
    } else if (event.type === "task.completed") {
        coachSetStatus(bubble, "任务完成");
    } else if (event.type === "run.finished") {
        if (coachPanel.prefix === "ws" && typeof refreshSharedPlan === "function") {
            refreshSharedPlan().catch(() => {});
        }
        coachPanel.sending = false;
        coachSetBusyVisible(false);
        const status = payload.status || "";
        if (status === "waiting_tool" || status === "awaiting_review") {
            const waitingChild = status === "waiting_tool";
            if (!String(bubble.textContent || "").trim()) {
                bubble.textContent = waitingChild
                    ? "任务暂时等待中, 完成后会继续并给出结果。"
                    : "任务已提交, 等待审核结果。";
            }
            coachSetStatus(bubble, waitingChild ? "等待子任务…" : "等待审核…");
            coachScroll();
            coachRefreshTaskCard().catch(() => {});
            return true;
        }
        if (status === "cancelled") {
            if (!String(bubble.textContent || "").trim()) bubble.textContent = "已取消生成。";
            coachSetStatus(bubble, "已取消");
            bubble.dataset.tone = "cancelled";
        } else if (status === "failed") {
            bubble.textContent = (bubble.textContent || "教练没有给出结论。") +
                (payload.error ? " (" + payload.error + ")" : "");
            bubble.dataset.tone = "error";
            coachSetStatus(bubble, "");
        } else if (status === "resumed") {
            if (!String(bubble.textContent || "").trim()) {
                bubble.textContent = "已转入新的续跑运行, 请继续关注进度。";
            }
            coachSetStatus(bubble, "已续跑");
        } else if (status === "partial" || status === "needs_review") {
            if (!String(bubble.textContent || "").trim()) {
                bubble.textContent = status === "partial"
                    ? "教练只完成了一部分，请看上面的步骤。"
                    : "任务已提交, 等待审核结果。";
            }
            coachSetStatus(bubble, coachMetaText(payload.usage) ||
                (status === "partial" ? "部分完成" : "等待审核…"));
            if (bubble._status) bubble._status.className = "coach-status coach-meta muted";
            if (payload.error) coachStepText(bubble, "原因: " + payload.error);
        } else {
            if (!bubble.textContent.trim()) bubble.textContent = "教练没有给出结论。";
            coachSetStatus(bubble, coachMetaText(payload.usage) || "");
            if (bubble._status) bubble._status.className = "coach-status coach-meta muted";
        }
        coachFinishAnswer(bubble);
        coachScroll();
        coachMarkRead().catch(() => {});
        coachRefreshTaskCard().catch(() => {});
        coachFlushQueue();
        return true;
    }
    return false;
}

/* 订阅运行事件: 优先 SSE, 断了就用游标轮询顶上。 */
function coachStream(runId, bubble) {
    coachStopStream();
    const cursor = {value: 0};
    let source = null;
    try {
        source = new EventSource("/api/ai/coach/runs/" + runId + "/events");
    } catch (error) {
        source = null;
    }
    const handle = event => {
        if (coachPanel.stream !== source) return;
        let row = {};
        try {
            row = JSON.parse(event.data || "{}");
        } catch (error) {
            row = {};
        }
        cursor.value = row.seq || cursor.value;
        if (!row.type) row.type = event.type;
        if (coachHandleEvent(bubble, row)) {
            coachPanel.finishedRuns[runId] = true;
            coachStopStream();
        }
    };
    if (source) {
        source.onmessage = handle;
        for (const type of ["model.delta", "run.finished", "run.started",
                            "tool.started", "tool.completed", "reasoning.delta",
                            "model.completed", "task.updated", "task.waiting",
                            "task.replanned", "task.completed", "artifact.patched",
                            "plan.updated", "validation.completed", "observation.saved"]) {
            source.addEventListener(type, handle);
        }
        source.onerror = () => {
            source.close();
            if (coachPanel.stream !== source) return;
            coachPanel.stream = null;
            coachPoll(runId, bubble, cursor.value);
        };
        coachPanel.stream = source;
        coachPanel.poll = null;
    } else {
        coachPoll(runId, bubble, cursor.value);
    }
}

async function coachPoll(runId, bubble, since) {
    if (coachPanel.poll) return;
    const maxFailures = 5;
    const state = {since: Number(since) || 0, failures: 0, timer: null};
    const halt = () => {
        if (state.timer) clearTimeout(state.timer);
        if (coachPanel.poll === state.timer) coachPanel.poll = null;
        state.timer = null;
    };
    const tick = async () => {
        const timer = state.timer;
        try {
            const packet = await api("/coach/runs/" + runId +
                "/events?since=" + state.since);
            if (coachPanel.poll !== timer) return;   // 已被停止或被新订阅替换
            state.failures = 0;
            let done = false;
            for (const event of packet.events || []) {
                const seq = Number(event && event.seq);
                if (Number.isFinite(seq) && seq > 0) {
                    // 游标只前进: 重复/乱序的旧事件不再应用一次以上。
                    if (seq <= state.since) continue;
                    state.since = seq;
                }
                if (coachHandleEvent(bubble, event)) {
                    done = true;
                    break;
                }
            }
            if (done) {
                coachPanel.finishedRuns[runId] = true;
                halt();
                return;
            }
            state.timer = setTimeout(tick, 700);
            coachPanel.poll = state.timer;
        } catch (error) {
            if (coachPanel.poll !== timer) return;
            state.failures += 1;
            if (state.failures >= maxFailures) {
                // 有界重试: 连续失败到上限才放弃, 不因一次瞬时错误永久停摆。
                halt();
                return;
            }
            const delay = Math.min(5000, 700 * Math.pow(2, state.failures));
            state.timer = setTimeout(tick, delay);
            coachPanel.poll = state.timer;
        }
    };
    state.timer = setTimeout(tick, 700);
    coachPanel.poll = state.timer;
}

function coachStopStream() {
    if (coachPanel.stream) {
        coachPanel.stream.close();
        coachPanel.stream = null;
    }
    if (coachPanel.poll) {
        clearTimeout(coachPanel.poll);
        coachPanel.poll = null;
    }
}
