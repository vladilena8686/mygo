"use strict";

const $ = id => document.getElementById(id);
const all = selector => [...document.querySelectorAll(selector)];
const colors = {b: "黑", w: "白"};
const actors = {human: "人类棋手", model: "API 模型", harness: "Harness 棋手", katago: "KataGo"};
const playerActorLabels = {human: "人类棋手", harness: "Harness 棋手", katago: "KataGo"};
const visitOptions = [25, 50, 100, 200, 400];
const effortLabels = {none: "关闭思考", minimal: "最低强度思考", low: "低强度思考", medium: "中等强度思考", high: "高强度思考", xhigh: "极高强度思考", max: "最高强度思考", unspecified: "强度未声明"};
const effortShortLabels = {none: "关闭思考", minimal: "最低强度", low: "低强度", medium: "中等强度", high: "高强度", xhigh: "极高强度", max: "最高强度", unspecified: "强度未声明"};
const effortOrder = ["none", "minimal", "low", "medium", "high", "xhigh", "max"];
/* 内置 agent 默认最高强度: 与后端 highest_effort 同序, 不取列表末位 (顺序不保证)。 */
function highestEffort(efforts) {
    const known = (efforts || []).filter(value => effortOrder.includes(value));
    if (known.length) return known.reduce((a, b) => effortOrder.indexOf(a) >= effortOrder.indexOf(b) ? a : b);
    return (efforts && efforts[efforts.length - 1]) || "max";
}
const views = {records: "我的棋谱", match: "对弈", game: "对局", practice: "习题练习",
    bench: "Go Bench", coach: "教练工作区", settings: "设置",
    courses: "课程", course: "课程", learn: "学习中"};
const statuses = {correct: "正确", wrong: "错解", illegal: "非法手", unanswered: "未作答", invalid_output: "输出无效"};
const columns = "ABCDEFGHJKLMNOPQRSTUVWXYZ";
const app = {overview: null, view: "coach", match: null, games: [], gamesRequest: 0,
    playerConfig: {b: null, w: null}, question: null, selection: null,
    solution: null, answerFeedback: null, answerLocked: false, pendingNotice: "",
    report: null, exportIds: [], job: null, benchParallel: [], benchJobs: [],
    matchBusy: false, matchRequest: 0, questionRequest: 0,
    selectedQuestions: new Set(), builderRank: "", builderUnits: [], builderSelection: new Map(),
    builderCategories: new Map(), builderEditId: "", builderMissing: 0,
    builderStep: "level", builderUnit: null, builderSet: null,
    practiceRank: "", practiceUnits: [], practiceUnit: null, unitCache: new Map(),
    benchRoute: {level: "", unit: 0, exercise: 0}, practiceStep: "level", practiceRevision: 0,
    benchMode: "practice", benchReportMode: false,
    recordsSeek: null, recordsSeeking: false,
    recordsCandidates: null, recordsPv: null, recordsAnalysis: {},
    recordsTrialMode: false, recordsTrial: null, recordsTrialBusy: false,
    recordsOwnership: null, recordsOwnKey: "", recordsOwnNote: "",
    recordsComments: {}, matchComments: {},
    unitSetCache: new Map(), exercises: [], exerciseNo: 0,
    exportedBenchmark: null, comparisonRevision: 0, comparisonResults: [], comparisonCategories: [],
    leaderSort: {key: "overall", dir: -1}, playerVisits: {b: 100, w: 100},
    providerDraft: null,
    records: [], recordsTotal: 0, recordsStats: null, recordsRequest: 0, recordsAnalyzed: "",
    recordsDetail: null, recordsScope: "mine", recordsJob: null, recordsJobState: null,
    recordsView: {state: null, latest: null, request: 0},
    coach: {sessions: [], session: null, context: null, stats: null, request: 0,
        workspace: null, attach: {}, attachKey: "",
        mode: "list", returnHash: "", attachByThread: {},
        recent: [], recentTotal: 0,
        history: {rows: [], total: 0, cursor: "", status: "active", search: ""},
        historyScroll: 0, wsPoll: null},
    ownership: null, ownershipKey: "", ownershipNote: "", score: null};

function node(tag, contents, className) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (contents != null) element.textContent = contents;
    return element;
}

function option(value, label) {
    return new Option(label, value);
}

function replaceOptions(element, items) {
    const previous = element.value;
    element.replaceChildren(...items.map(([value, label]) => option(value, label)));
    if (items.some(([value]) => value === previous)) element.value = previous;
}

/* 服务端错误直传前的人话化: 写给用户看的中文提示原样保留;
 * Python 异常腔 (invalid literal / Traceback 等) 与超长原文不直传,
 * 换成可执行的下一步提示。 */
function friendlyErrorMessage(raw, status) {
    const text = String(raw || "").trim();
    const technical = new RegExp(
        "invalid literal|Traceback|KeyError|ValueError|TypeError|AttributeError|not subscriptable"
        + "|object of type|unhashable|line \\d+|in <module>|File \"|MaxRetryError"
        + "|Expecting value|JSONDecodeError", "i").test(text);
    if (technical) return "操作未完成：服务器返回了无法直接显示的错误。"
        + "请刷新页面后重试；若反复出现，请重启本地服务。";
    if (!text) return status === 404 ? "找不到相关数据，请刷新列表后重试。"
        : "请求失败，请刷新页面后重试。";
    if (text.startsWith("未知路径") || text.startsWith("未知的工作台请求")
            || text.startsWith("这个地址无法识别"))
        return "这个地址无法识别，请刷新页面或返回工作台首页后重试。";
    return text.length > 220 ? text.slice(0, 220) + "…" : text;
}

async function api(path = "", body) {
    let response;
    try {
        response = await fetch("/api/ai" + path, body === undefined ? {} : {
            method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)
        });
    } catch {
        throw new Error("无法连接本地服务，请确认工作台服务正在运行，然后刷新页面重试。");
    }
    let packet = null;
    try {
        packet = await response.json();
    } catch {
        packet = null;
    }
    if (!response.ok) {
        const error = new Error(friendlyErrorMessage(packet?.error, response.status));
        if (packet?.code) error.code = packet.code;
        throw error;
    }
    return packet;
}

function notice(message = "", error = false) {
    const target = $("notice");
    target.hidden = !message;
    target.textContent = message;
    target.dataset.tone = error ? "error" : "info";
}

async function busy(button, action) {
    notice();
    if (button) {
        button.disabled = true;
        button.setAttribute("aria-busy", "true");
    }
    try {
        await action();
    } catch (error) {
        notice(error.message, true);
    } finally {
        if (button) {
            button.disabled = false;
            button.removeAttribute("aria-busy");
        }
        syncButtons();
    }
}

function record(label, detail, action) {
    const button = node("button", null, "record");
    button.type = "button";
    button.append(node("span", label), node("span", detail));
    button.onclick = () => busy(button, action);
    return button;
}

/* 两段式确认删除: 首击按钮变「确认删除?」并标红, 同时在通知区说明删什么、
 * 不可恢复、取消方式; 3 秒内再点才执行, 按 Esc 可取消 (读屏可听见说明)。 */
function armDelete(button, action, name = "") {
    const disarm = silent => {
        delete button.dataset.armed;
        button.textContent = button.dataset.label || "删除";
        button.classList.remove("armed");
        if (button._disarmKey) {
            document.removeEventListener("keydown", button._disarmKey, true);
            button._disarmKey = null;
        }
        if (!silent) notice("已取消删除。");
    };
    if (button.dataset.armed) {
        button._disarmKey && document.removeEventListener("keydown", button._disarmKey, true);
        button._disarmKey = null;
        delete button.dataset.armed;
        button.classList.remove("armed");
        button.textContent = button.dataset.label || "删除";
        busy(button, action);
        return;
    }
    button.dataset.armed = "true";
    button.dataset.label = button.textContent;
    button.textContent = "确认删除? 再点一次执行";
    button.classList.add("armed");
    button.setAttribute("aria-label", "确认删除" + (name ? "《" + name + "》" : ""));
    button._disarmKey = event => {
        if (event.key === "Escape" && button.dataset.armed) {
            event.preventDefault();
            disarm(false);
        }
    };
    document.addEventListener("keydown", button._disarmKey, true);
    notice("将删除" + (name ? "《" + name + "》" : "这项内容")
        + "，删除后不可恢复。3 秒内再次点击「确认删除」才执行，按 Esc 可取消。");
    setTimeout(() => {
        if (button.dataset.armed) disarm(true);
    }, 3000);
}

async function deleteReport(id) {
    const overview = await api("/reports/delete", {id});
    if (app.report?.id === id) app.report = null;
    setOverview(overview);
    await loadComparisons().catch(() => {});
    if (location.hash.startsWith("#bench/report/")) location.hash = "#bench";
    notice("已删除该测评结果");
}

function fileDownload(filename, data) {
    const object = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], {type: "application/json"}));
    const link = node("a");
    link.href = object;
    link.download = filename;
    link.click();
    setTimeout(() => URL.revokeObjectURL(object), 2000);
}

class Board {
    constructor(id, onPick) {
        this.canvas = $(id);
        this.canvas.width = this.canvas.height = 720;
        this.ctx = this.canvas.getContext("2d");
        this.onPick = onPick;
        this.state = null;
        this.focus = null;
        this.selected = null;
        this.markers = [];
        this.canvas.addEventListener("pointermove", event => {
            if (event.pointerType === "mouse" && this.playable) {
                this.focus = this.hit(event);
                this.draw();
            }
        });
        this.canvas.addEventListener("pointerleave", () => {
            this.focus = null;
            this.draw();
        });
        this.canvas.addEventListener("click", event => {
            const point = this.hit(event);
            if (this.playable && point) this.onPick(this.coordinate(point));
        });
        this.canvas.addEventListener("keydown", event => {
            if (!this.playable) return;
            const delta = {ArrowUp: [0, -1], ArrowDown: [0, 1], ArrowLeft: [-1, 0], ArrowRight: [1, 0]};
            if (event.key in delta) {
                event.preventDefault();
                const middle = Math.floor(this.size / 2);
                const point = this.focus || [middle, middle];
                this.focus = point.map((value, axis) => Math.max(0, Math.min(this.size - 1, value + delta[event.key][axis])));
                this.canvas.setAttribute("aria-label", "围棋棋盘，当前交叉点 " + this.coordinate(this.focus));
                this.draw();
            } else if (event.key === "Enter" || event.key === " ") {
                event.preventDefault();
                if (this.focus) this.onPick(this.coordinate(this.focus));
            }
        });
    }

    render(state, config = {}) {
        this.state = state;
        const size = state?.size || config.size || 9;
        if (size !== this.size) this.focus = null;
        this.size = size;
        this.playable = Boolean(config.playable);
        this.selected = config.selected || null;
        this.markers = config.markers || [];
        this.ownership = config.ownership || null;
        this.owner = config.owner || null;
        this.dead = new Set(config.dead || []);
        this.canvas.classList.toggle("playable", this.playable);
        this.margin = 57;
        this.gap = (720 - 2 * this.margin) / (this.size - 1);
        this.draw();
    }

    hit(event) {
        const box = this.canvas.getBoundingClientRect();
        const point = [[event.clientX, box.left, box.width], [event.clientY, box.top, box.height]]
            .map(([position, origin, extent]) => Math.round(((position - origin) * 720 / extent - this.margin) / this.gap));
        return point.some(value => value < 0 || value >= this.size) ? null : point;
    }

    point(coord) {
        if (!coord || coord === "pass") return null;
        return [columns.indexOf(coord[0]), this.size - Number(coord.slice(1))];
    }

    coordinate(point) {
        return columns[point[0]] + (this.size - point[1]);
    }

    circle(x, y, radius, fill, stroke, width = 2) {
        const ctx = this.ctx;
        ctx.beginPath();
        ctx.arc(x, y, radius, 0, 2 * Math.PI);
        if (fill) {
            ctx.fillStyle = fill;
            ctx.fill();
        }
        if (stroke) {
            ctx.lineWidth = width;
            ctx.strokeStyle = stroke;
            ctx.stroke();
        }
    }

    draw() {
        if (!this.size) return;
        const ctx = this.ctx;
        const margin = this.margin;
        const last = 720 - margin;
        const wood = ctx.createLinearGradient(0, 0, 720, 690);
        wood.addColorStop(0, "#edcf97");
        wood.addColorStop(.56, "#e6bd83");
        wood.addColorStop(1, "#d9a969");
        ctx.fillStyle = wood;
        ctx.fillRect(0, 0, 720, 720);
        for (let i = 0; i < 86; i += 1) {
            const y = 9 * i + 5 * Math.sin(7 * i);
            ctx.strokeStyle = i % 5 === 0 ? "#fff2cd30" : "#7e543114";
            ctx.lineWidth = i % 7 === 0 ? 2.7 : .9;
            ctx.beginPath();
            ctx.moveTo(0, y);
            ctx.bezierCurveTo(210, y + 12 * Math.cos(i), 530, y - 10 * Math.sin(i), 720, y + 6 * Math.cos(i));
            ctx.stroke();
        }
        ctx.strokeStyle = "#654b2e";
        ctx.lineWidth = this.size > 13 ? 1.25 : 1.55;
        ctx.beginPath();
        for (let i = 0; i < this.size; i += 1) {
            const p = margin + this.gap * i;
            ctx.moveTo(p, margin);
            ctx.lineTo(p, last);
            ctx.moveTo(margin, p);
            ctx.lineTo(last, p);
        }
        ctx.stroke();
        ctx.font = "600 17px system-ui";
        ctx.fillStyle = "#63482b";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        for (let i = 0; i < this.size; i += 1) {
            const p = margin + this.gap * i;
            ctx.fillText(columns[i], p, 26);
            ctx.fillText(columns[i], p, 694);
            ctx.fillText(this.size - i, 26, p);
            ctx.fillText(this.size - i, 694, p);
        }
        const midpoint = Math.floor(this.size / 2);
        const offset = this.size < 13 ? 2 : 3;
        const stars = [offset, midpoint, this.size - 1 - offset];
        for (const x of stars) {
            for (const y of stars) {
                if (this.size < 19 && (x === midpoint) !== (y === midpoint)) continue;
                this.circle(margin + x * this.gap, margin + y * this.gap, 3.8, "#664b2e");
            }
        }
        const radius = this.gap * .455;
        if (this.ownership && this.ownership.length >= this.size * this.size) {
            const half = this.gap * .33;
            for (let y = 0; y < this.size; y += 1) {
                for (let x = 0; x < this.size; x += 1) {
                    const value = this.ownership[y * this.size + x];
                    const strength = Math.min(.6, Math.abs(value) * .72);
                    if (strength < .08) continue;
                    ctx.fillStyle = value > 0 ? `rgba(24,31,27,${strength})` : `rgba(252,248,236,${strength})`;
                    ctx.fillRect(margin + x * this.gap - half, margin + y * this.gap - half, half * 2, half * 2);
                }
            }
        }
        for (const [row, values] of (this.state?.board || []).entries()) {
            for (const [col, color] of values.entries()) {
                if (!color) continue;
                const x = margin + col * this.gap;
                const y = margin + row * this.gap;
                const dead = this.dead.has(this.coordinate([col, row]));
                const fill = ctx.createRadialGradient(x - radius * .34, y - radius * .44, radius * .12, x, y, radius);
                fill.addColorStop(0, color === 1 ? "#575950" : "#fff9e8");
                fill.addColorStop(1, color === 1 ? "#161e1b" : "#d7cdb7");
                ctx.globalAlpha = dead ? .34 : 1;
                ctx.shadowColor = "#422e1c60";
                ctx.shadowBlur = radius * .23;
                ctx.shadowOffsetY = radius * .12;
                this.circle(x, y, radius, fill, color === 1 ? "#1c231d" : "#aa987c", 1.3);
                ctx.shadowColor = "transparent";
                ctx.globalAlpha = 1;
                if (dead) {
                    const reach = radius * .5;
                    ctx.strokeStyle = "#a54339";
                    ctx.lineWidth = Math.max(2, radius * .16);
                    ctx.beginPath();
                    ctx.moveTo(x - reach, y - reach);
                    ctx.lineTo(x + reach, y + reach);
                    ctx.moveTo(x + reach, y - reach);
                    ctx.lineTo(x - reach, y + reach);
                    ctx.stroke();
                }
            }
        }
        if (this.owner) {
            const half = this.gap * .2;
            for (let y = 0; y < this.size; y += 1) {
                for (let x = 0; x < this.size; x += 1) {
                    const side = this.owner[y]?.[x];
                    if (!side || this.state?.board?.[y]?.[x]) continue;
                    const px = margin + x * this.gap;
                    const py = margin + y * this.gap;
                    ctx.fillStyle = side === 1 ? "#1d2420" : "#fdf9ec";
                    ctx.fillRect(px - half, py - half, half * 2, half * 2);
                    ctx.strokeStyle = side === 1 ? "#1d2420" : "#8f846f";
                    ctx.lineWidth = 1.2;
                    ctx.strokeRect(px - half, py - half, half * 2, half * 2);
                }
            }
        }
        const lastMove = this.point(this.state?.last_move?.coord);
        if (lastMove) {
            this.circle(margin + lastMove[0] * this.gap, margin + lastMove[1] * this.gap,
                Math.max(4, radius * .26), "#c23b2e", "#fff1d2", 1.5);
        }
        const pick = this.point(this.selected);
        if (pick) this.circle(margin + pick[0] * this.gap, margin + pick[1] * this.gap, radius * .75, "#3a8fd97d", "#1f6fb8", 3);
        if (this.playable && this.focus && !this.state?.board?.[this.focus[1]]?.[this.focus[0]]) {
            this.circle(margin + this.focus[0] * this.gap, margin + this.focus[1] * this.gap, radius * .8, null, "#1f6fb8", 2);
        }
        for (const marker of this.markers) {
            const p = this.point(marker.coord);
            if (!p || p.some(value => value < 0 || value >= this.size)) continue;
            if (marker.label != null) {
                const bx = margin + p[0] * this.gap;
                const by = margin + p[1] * this.gap;
                this.circle(bx, by, radius * .62, "#2f6f8f", "#ffffff", 2);
                const context = this.canvas.getContext("2d");
                context.fillStyle = "#ffffff";
                context.font = "bold " + Math.round(radius * .72) + "px sans-serif";
                context.textAlign = "center";
                context.textBaseline = "middle";
                context.fillText(String(marker.label), bx, by + 1);
                continue;
            }
            const color = marker.mark === "correct" ? "#2c6953" : marker.mark === "wrong" ? "#a54339" :
                // selected: 学生未判定选择 (中性蓝, 不暗示对错); demo: 教练演示标记 (蓝环)。
                marker.mark === "selected" ? "#3a6ea5" : marker.mark === "demo" ? "#2f6f8f" : "#604c35";
            const x = margin + p[0] * this.gap;
            const y = margin + p[1] * this.gap;
            if (marker.ring) {
                this.circle(x, y, radius * .76, null, "#fff1d2", 7);
                this.circle(x, y, radius * .76, null, color, 4);
            } else {
                this.circle(x, y, radius * .32, color, "#fff1d2", 2);
            }
        }
    }
}

const matchBoard = new Board("match-board", play);
const puzzleBoard = new Board("puzzle-board", selectAnswer);
const recordsBoard = new Board("records-board", coord => trialMove(coord));
const reportBoard = new Board("report-board");
const scoreBoard = new Board("score-board", toggleDead);

function gameRoute(id) {
    return "/matches/" + encodeURIComponent(id);
}

function setConnection(id, label, ready) {
    const marker = node("i");
    $(id).replaceChildren(marker, document.createTextNode(label));
    $(id).classList.toggle("ready", ready);
}

function modelLabel(id) {
    const row = app.overview?.models?.find(entry => entry.id === id);
    return row?.name || id || "未配置模型";
}

function renderModelButtons() {
    const config = app.overview.model_config;
    const models = app.overview.models || [];
    const model = models.find(entry => entry.id === config.model);
    const name = model?.name || (models.length ? config.model : "未配置模型");
    for (const button of all("[data-model-picker]")) {
        button.querySelector(".model-name").textContent = name;
        button.setAttribute("aria-label", "选择模型，" + name);
    }
    const effort = effortLabels[config.effort] || config.effort;
    for (const button of all("[data-effort-picker]")) {
        button.querySelector(".model-effort").textContent = effortShortLabels[config.effort] || effort;
        button.title = effort;
        button.setAttribute("aria-label", "选择思考强度，" + effort);
    }
    for (const id of ["player-b", "player-w"]) {
        $(id).querySelector('[value="model"]').textContent = name;
    }
    renderPlayerSelects();
}

function playerConfig(color) {
    const fallback = app.overview?.model_config;
    if (!app.playerConfig[color]) {
        const fallbackEntry = app.overview?.models?.find(row => row.id === fallback?.model);
        app.playerConfig[color] = {model: fallback?.model,
            effort: fallback?.effort || highestEffort(fallbackEntry?.efforts)};
    }
    const config = app.playerConfig[color];
    const entry = app.overview?.models?.find(row => row.id === config.model);
    if (!entry) {
        const first = app.overview?.models?.[0];
        if (first) app.playerConfig[color] = {model: first.id, effort: highestEffort(first.efforts)};
    } else if (!entry.efforts.includes(config.effort)) {
        config.effort = highestEffort(entry.efforts);
    }
    return app.playerConfig[color];
}

function renderPlayerSelects() {
    for (const color of ["b", "w"]) {
        const select = $("player-" + color);
        const trigger = document.querySelector(`[data-player-picker="${color}"]`);
        const effortButton = document.querySelector(`[data-player-effort="${color}"]`);
        if (!select || !trigger || !effortButton) continue;
        const config = playerConfig(color);
        const modelName = modelLabel(config.model);
        const effort = config.effort ||
            highestEffort(app.overview?.models?.find(row => row.id === config.model)?.efforts);
        const actor = select.value;
        const label = actor === "model" ? modelName : (playerActorLabels[actor] || select.selectedOptions[0]?.textContent || actor);
        trigger.querySelector(".player-name").textContent = label;
        trigger.title = label;
        if (actor === "model") {
            const efforText = effortLabels[effort] || effort;
            effortButton.hidden = false;
            effortButton.querySelector(".player-effort").textContent = effortShortLabels[effort] || efforText;
            effortButton.title = "思考强度：" + efforText;
            effortButton.setAttribute("aria-label", "选择思考强度，" + efforText);
        } else if (actor === "katago") {
            const visits = app.playerVisits[color];
            effortButton.hidden = false;
            effortButton.querySelector(".player-effort").textContent = visits + " visits";
            effortButton.title = "KataGo 计算量：" + visits + " visits（visits = 访问数：每一步评估的候选点数量，越大决策越准、等待越久）";
            effortButton.setAttribute("aria-label", "选择 KataGo 计算量，" + visits
                + " visits（访问数，每步评估的候选点数量）");
        } else {
            effortButton.hidden = true;
        }
    }
}

function closeModelMenus() {
    for (const trigger of all('[data-model-picker][aria-expanded="true"], [data-effort-picker][aria-expanded="true"], [data-player-picker][aria-expanded="true"], [data-player-effort][aria-expanded="true"]')) {
        trigger.setAttribute("aria-expanded", "false");
    }
    for (const menu of all("[data-model-menu], [data-player-menu]")) menu.hidden = true;
}

function modelMenuOption(label, selected, pick) {
    const button = node("button", label, "model-option");
    button.type = "button";
    button.setAttribute("role", "option");
    button.setAttribute("aria-selected", selected ? "true" : "false");
    button.onclick = pick;
    return button;
}

async function applyModelConfig(model, effort, trigger) {
    const config = app.overview.model_config;
    closeModelMenus();
    if (config.model === model && config.effort === effort) return;
    trigger.disabled = true;
    trigger.setAttribute("aria-busy", "true");
    try {
        setOverview(await api("/model", {model, effort}));
    } catch (error) {
        notice(error.message, true);
    } finally {
        trigger.disabled = false;
        trigger.removeAttribute("aria-busy");
    }
}

function toggleModelMenu(trigger, kind) {
    const select = trigger.closest("[data-model-select]");
    const menu = select.querySelector("[data-model-menu]");
    const expanded = trigger.getAttribute("aria-expanded") === "true";
    closeModelMenus();
    if (expanded) return;
    if (!app.overview?.model_config) {   // 概览还没加载完就点选择器: 提示稍候, 不崩。
        notice("模型列表加载中，请稍候再选", true);
        return;
    }
    const config = app.overview.model_config;
    const models = app.overview.models || [];
    const current = models.find(entry => entry.id === config.model) || models[0];
    if (!current) {
        notice("还没有可用模型，请先在设置 › 模型中配置提供商", true);
        return;
    }
    menu.replaceChildren();
    menu.setAttribute("aria-label", kind === "effort" ? "选择思考强度" : "选择模型");
    if (kind === "effort") {
        for (const value of [...new Set(current.efforts)]) {
            menu.append(modelMenuOption(effortLabels[value] || value, value === config.effort,
                () => applyModelConfig(config.model, value, trigger)));
        }
    } else {
        for (const model of models) {
            const effort = model.efforts.includes(config.effort) ? config.effort :
                highestEffort(model.efforts);
            menu.append(modelMenuOption(model.name, model.id === config.model,
                () => applyModelConfig(model.id, effort, trigger)));
        }
    }
    menu.hidden = false;
    trigger.setAttribute("aria-expanded", "true");
}

function togglePlayerMenu(trigger) {
    const color = trigger.dataset.playerPicker;
    const select = $("player-" + color);
    const menu = trigger.closest("[data-player-select]").querySelector("[data-player-menu]");
    const expanded = trigger.getAttribute("aria-expanded") === "true";
    closeModelMenus();
    if (expanded) return;
    const config = app.overview?.model_config;
    const models = app.overview?.models || [];
    const items = [];
    for (const model of models) {
        const mine = playerConfig(color).model;
        items.push(modelMenuOption(model.name, select.value === "model" && mine === model.id,
            () => choosePlayerModel(select, model)));
    }
    items.push(
        modelMenuOption("人类棋手", select.value === "human", () => choosePlayerActor(select, "human")),
        modelMenuOption("Harness 棋手", select.value === "harness", () => choosePlayerActor(select, "harness")),
        modelMenuOption("KataGo", select.value === "katago", () => choosePlayerActor(select, "katago"))
    );
    menu.replaceChildren(...items);
    menu.hidden = false;
    trigger.setAttribute("aria-expanded", "true");
}

function choosePlayerActor(select, value) {
    select.value = value;
    select.dispatchEvent(new Event("change", {bubbles: true}));
    closeModelMenus();
    renderPlayerSelects();
}

function choosePlayerModel(select, model) {
    const color = select.id === "player-b" ? "b" : "w";
    const current = playerConfig(color);
    const effort = model.efforts.includes(current.effort) ? current.effort :
        highestEffort(model.efforts);
    app.playerConfig[color] = {model: model.id, effort};
    select.value = "model";
    select.dispatchEvent(new Event("change", {bubbles: true}));
    closeModelMenus();
    renderPlayerSelects();
}

function togglePlayerEffort(trigger) {
    const color = trigger.dataset.playerEffort;
    const select = $("player-" + color);
    const menu = trigger.closest("[data-player-select]").querySelector("[data-player-menu]");
    const expanded = trigger.getAttribute("aria-expanded") === "true";
    closeModelMenus();
    if (expanded) return;
    if (select.value === "model") {
        const config = playerConfig(color);
        const entry = app.overview.models.find(row => row.id === config.model) || app.overview.models[0];
        if (!entry) return;
        menu.setAttribute("aria-label", "选择思考强度");
        menu.replaceChildren(...[...new Set(entry.efforts)].map(value =>
            modelMenuOption(effortLabels[value] || value, value === config.effort, () => {
                app.playerConfig[color] = {model: entry.id, effort: value};
                closeModelMenus();
                renderPlayerSelects();
            })));
    } else if (select.value === "katago") {
        menu.setAttribute("aria-label", "选择 KataGo 计算量");
        menu.replaceChildren(...visitOptions.map(value =>
            modelMenuOption(value + " visits", value === app.playerVisits[color], () => {
                app.playerVisits[color] = value;
                closeModelMenus();
                renderPlayerSelects();
            })));
    } else {
        return;
    }
    menu.hidden = false;
    trigger.setAttribute("aria-expanded", "true");
}

function bindPickerTrigger(trigger, open, wrapSelector, menuSelector) {
    trigger.onclick = open;
    trigger.onkeydown = event => {
        if (event.key !== "ArrowDown") return;
        event.preventDefault();
        if (trigger.getAttribute("aria-expanded") !== "true") open();
        const menu = trigger.closest(wrapSelector).querySelector(menuSelector);
        (menu.querySelector('[aria-selected="true"]') || menu.querySelector(".model-option"))?.focus();
    };
}

function bindModelTriggers() {
    for (const trigger of all("[data-model-picker]")) {
        bindPickerTrigger(trigger, () => toggleModelMenu(trigger, "model"),
            "[data-model-select]", "[data-model-menu]");
    }
    for (const trigger of all("[data-effort-picker]")) {
        bindPickerTrigger(trigger, () => toggleModelMenu(trigger, "effort"),
            "[data-model-select]", "[data-model-menu]");
    }
    for (const trigger of all("[data-player-picker]")) {
        bindPickerTrigger(trigger, () => togglePlayerMenu(trigger),
            "[data-player-select]", "[data-player-menu]");
    }
    for (const trigger of all("[data-player-effort]")) {
        bindPickerTrigger(trigger, () => togglePlayerEffort(trigger),
            "[data-player-select]", "[data-player-menu]");
    }
    for (const menu of all("[data-model-menu], [data-player-menu]")) {
        menu.onkeydown = event => {
            if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return;
            event.preventDefault();
            const options = [...menu.querySelectorAll(".model-option")];
            const index = options.indexOf(document.activeElement);
            const target = event.key === "ArrowDown" ? index + 1 :
                event.key === "ArrowUp" ? (index <= 0 ? 0 : index - 1) :
                event.key === "Home" ? 0 : options.length - 1;
            options[Math.max(0, Math.min(options.length - 1, target))]?.focus();
        };
    }
    document.addEventListener("pointerdown", event => {
        if (!event.target.closest("[data-model-select], [data-player-select]")) closeModelMenus();
    });
    document.addEventListener("keydown", event => {
        if (event.key !== "Escape") return;
        const trigger = document.querySelector('[data-model-picker][aria-expanded="true"], [data-effort-picker][aria-expanded="true"], [data-player-picker][aria-expanded="true"], [data-player-effort][aria-expanded="true"]');
        if (!trigger) return;
        closeModelMenus();
        trigger.focus();
    });
}

function renderBenchmarkSelection() {
    const selected = app.overview.benchmarks?.find(item => item.id === $("benchmark-select").value);
    $("benchmark-description").textContent = selected ?
        [selected.description, "版本 " + selected.version, selected.total + " 道固定题"].filter(Boolean).join(" · ") :
        "请建立或导入一套基准";
    const cap = selected?.protocol?.max_output_tokens;
    const tokenNote = $("bench-token-note");
    if (tokenNote && cap) {
        tokenNote.textContent = "每题输出上限 " + cap.toLocaleString() + " tokens，每题一次作答。";
    }
    loadComparisons().catch(error => notice(error.message, true));
}

/* 排行榜分列: 综合 (总正确率) + 用户给题目设的分类各一列 (源自 comparisons 的分类聚合)。 */
function leaderValue(row, key) {
    return key === "overall" ? row.m.overall : (row.cats[key.slice(4)]?.pct ?? null);
}

function renderLeaderboard() {
    const pane = $("benchmark-comparison");
    const results = app.comparisonResults || [];
    if (!pane || !results.length) return;
    const sort = app.leaderSort || {key: "overall", dir: -1};
    const categoryNames = app.comparisonCategories?.length ? app.comparisonCategories :
        [...new Set(results.flatMap(result => (result.categories || []).map(cell => cell.name)))];
    const columns = ["overall", ...categoryNames.map(name => "cat:" + name)];
    const rows = results.map(result => {
        const total = Math.max(0, result.total || 0);
        const cats = {};
        for (const cell of result.categories || []) {
            cats[cell.name] = {correct: cell.correct, total: cell.total,
                pct: cell.total ? cell.correct / cell.total * 100 : null};
        }
        return {result, cats, m: {overall: total ? (result.correct || 0) / total * 100 : 0}};
    });
    const bestOf = {};
    for (const key of columns) {
        const values = rows.map(row => leaderValue(row, key)).filter(value => value !== null);
        bestOf[key] = values.length ? Math.max(...values) : null;
    }
    rows.sort((a, b) => {
        const av = leaderValue(a, sort.key), bv = leaderValue(b, sort.key);
        return sort.dir * ((av === null ? -1 : av) - (bv === null ? -1 : bv)) ||
            b.m.overall - a.m.overall || (b.result.created || "").localeCompare(a.result.created || "");
    });
    const meter = (value, gray) => {
        const bar = node("div", null, "board-meter" + (gray ? " gray" : ""));
        const fill = document.createElement("i");
        fill.style.width = Math.min(100, Math.max(0, value)) + "%";
        bar.append(fill);
        return bar;
    };
    const valueCell = (value, isBest, big) => {
        const cell = node("td");
        if (value === null) {
            cell.append(node("span", "—", "board-sub muted"));
            return cell;
        }
        const num = node("span", value.toFixed(1),
            big ? "board-score" : "board-sub" + (isBest ? " best" : ""));
        if (!big && isBest) num.append(node("sup", "•", "board-dot"));
        cell.append(num, meter(value, big ? false : !isBest));
        return cell;
    };
    const table = node("table");
    const thead = node("thead");
    const header = node("tr");
    header.append(node("th", "排名"), node("th", "模型"));
    for (const key of columns) {
        const label = key === "overall" ? "综合" : key.slice(4);
        const th = node("th");
        const active = sort.key === key;
        if (active) th.setAttribute("aria-sort", sort.dir < 0 ? "descending" : "ascending");
        const button = node("button", null, "board-sort" + (active ? " active" : ""));
        button.type = "button";
        button.append(document.createTextNode(label),
            node("span", active ? (sort.dir < 0 ? "↓" : "↑") : "↕", "board-sort-mark"));
        button.onclick = () => {
            if (app.leaderSort.key === key) app.leaderSort.dir *= -1;
            else app.leaderSort = {key, dir: -1};
            renderLeaderboard();
        };
        th.append(button);
        header.append(th);
    }
    header.append(node("th", "操作"));
    thead.append(header);
    const tbody = node("tbody");
    rows.forEach((rowData, index) => {
        const {result, m} = rowData;
        const row = node("tr");
        if (app.report && app.report.id === result.id) row.className = "current";
        row.append(node("td", String(index + 1).padStart(2, "0"), "board-rank"));
        const rawName = result.model || "未知模型";
        const displayName = rawName.replace(/^[^:]*:/, "") || rawName;
        const cell = node("td");
        const identity = node("span", null, "board-model");
        identity.title = rawName;
        const texts = node("span");
        texts.append(node("span", displayName, "board-model-name"));
        const sub = node("span", null, "board-model-sub");
        const source = result.model_config?.transport === "harness" ? " · Harness" : "";
        sub.append(node("span", (effortShortLabels[result.model_config?.effort] ||
            result.model_config?.effort || "旧测评") + source, "board-tag"));
        sub.append(node("span", (result.created || "").slice(0, 10), "board-date"));
        texts.append(sub);
        identity.append(node("span", displayName.slice(0, 1).toUpperCase(), "board-avatar"), texts);
        cell.append(identity);
        row.append(cell);
        const overall = node("td");
        overall.append(node("span", m.overall.toFixed(1), "board-score"), meter(m.overall, false),
            node("p", result.correct + "/" + result.total + " 题正确", "board-count"));
        row.append(overall);
        for (const name of categoryNames) {
            const pct = rowData.cats[name]?.pct ?? null;
            row.append(valueCell(pct, pct !== null && pct === bestOf["cat:" + name], false));
        }
        const action = node("td");
        const actions = node("span", null, "board-actions");
        const view = node("button", "查看报告", "button secondary compact");
        view.type = "button";
        view.onclick = event => {
            event.stopPropagation();
            busy(view, () => openReport(result.id));
        };
        const exportBtn = node("button", "导出", "button secondary compact");
        exportBtn.type = "button";
        exportBtn.title = "导出这份报告 JSON";
        exportBtn.setAttribute("aria-label", "导出 " + displayName + " 的测评报告");
        exportBtn.onclick = event => {
            event.stopPropagation();
            busy(exportBtn, async () => {
                fileDownload("go-bench-" + result.id + ".json",
                    await api("/reports/" + encodeURIComponent(result.id)));
            });
        };
        actions.append(view, exportBtn);
        action.append(actions);
        row.append(action);
        row.onclick = () => openReport(result.id).catch(error => notice(error.message, true));
        tbody.append(row);
    });
    table.append(thead, tbody);
    pane.replaceChildren(table);
    const meta = $("bench-board-meta");
    if (meta) {
        const label = sort.key === "overall" ? "综合" : (sort.key || "").slice(4) || "综合";
        meta.textContent = results.length + " 次测评 · 按" + label +
            (sort.dir < 0 ? "降序" : "升序");
    }
}

async function loadComparisons() {
    const revision = ++app.comparisonRevision;
    const id = $("benchmark-select").value;
    if (!id) return;
    const data = await api("/comparisons/" + encodeURIComponent(id));
    if (revision !== app.comparisonRevision) return;
    app.comparisonResults = data.results || [];
    app.comparisonCategories = data.category_names || [];
    if (!data.results.length) {
        $("benchmark-comparison").replaceChildren(node("p", "该基准还没有测评成绩，运行一次测评后这里会生成排行榜。", "empty"));
        const meta = $("bench-board-meta");
        if (meta) meta.textContent = "";
        return;
    }
    renderLeaderboard();
}

function levelKeys() {
    const keys = ["starter"];
    for (let rank = 18; rank >= 1; --rank) keys.push(rank + "k");
    for (let step = 1; step <= 18; ++step) keys.push(step / 2 + "d");
    return keys;
}

function levelCounts(rank) {
    const group = app.overview?.levels?.[rank] || {};
    return {units: Object.keys(group).length,
        total: Object.values(group).reduce((sum, count) => sum + count, 0)};
}

function svgIcon(name, className) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("aria-hidden", "true");
    if (className) svg.setAttribute("class", className);
    const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    use.setAttribute("href", "#icon-" + name);
    svg.append(use);
    return svg;
}

function getUnits(rank) {
    if (!app.unitCache.has(rank)) {
        app.unitCache.set(rank, api("/units?rank=" + encodeURIComponent(rank)).then(data => data.units)
            .catch(error => {
                app.unitCache.delete(rank);
                throw error;
            }));
    }
    return app.unitCache.get(rank);
}

function unitProgress(unit) {
    const row = (app.overview?.training?.units || []).find(item =>
        item.rank === unit.rank && item.topic === unit.topic);
    return {solved: Math.min(row?.solved || 0, unit.total), correct: row?.correct || 0};
}

function renderLevelGrid(container, selected, pick) {
    container.replaceChildren(...levelKeys().map(rank => {
        const counts = levelCounts(rank);
        const tile = node("button", null, "level-tile");
        tile.type = "button";
        tile.dataset.rank = rank;
        tile.disabled = !counts.total;
        tile.setAttribute("aria-pressed", String(rank === selected));
        if (!counts.total) tile.title = "该级别暂未收录题目，可从「入门」开始练习";
        const body = node("span", null, "level-body");
        const sub = !counts.total ? "暂未收录" :
            rank === "starter" && container.id === "practice-levels"
                ? counts.total + " 题 · 新手从这里开始" : counts.total + " 题";
        body.append(node("span", rankLabel(rank), "level-name"),
            node("small", sub, "level-sub"));
        tile.append(node("span", "Lv.", "level-badge"), body);
        tile.onclick = () => pick(rank);
        return tile;
    }));
}

function unitCard(unit, selected, action, pick) {
    const progress = unitProgress(unit);
    const card = node("button", null, "unit-card");
    card.type = "button";
    card.setAttribute("aria-pressed", String(selected));
    card.setAttribute("aria-label", action + "：" + rankLabel(unit.rank) +
        "第 " + unit.unit + " 单元 " + unit.topic + "，共 " + unit.total + " 题");
    card.append(svgIcon("book", "unit-book"),
        node("span", "第 " + unit.unit + " 单元", "unit-order"),
        node("strong", unit.topic, "unit-topic"),
        node("span", progress.solved + " / " + unit.total, "unit-progress"));
    const command = node("span", action, "unit-command");
    if (action === "移除测试集") command.classList.add("remove");
    card.append(command);
    card.onclick = () => pick(unit);
    return card;
}

function renderPracticeCatalog() {
    if (!app.overview) return;
    const route = app.benchRoute;
    const rank = route.level && levelCounts(route.level).total ? route.level : "";
    renderLevelGrid($("practice-levels"), rank, pickPracticeRank);
    if (!rank) {
        showPracticeStep("level");
        resetPracticeBoard();
        return;
    }
    if (!route.unit) {
        showPracticeStep("unit");
        resetPracticeBoard();
        $("practice-unit-heading").textContent = rankLabel(rank) + " · 选择题型";
        loadPracticeUnits(rank).catch(error => notice(error.message, true));
        return;
    }
    loadPracticeStep(rank, route.unit, route.exercise).catch(error => {
        notice(error.message, true);
        goBench({level: rank});
    });
}

function benchRouteHash(route) {
    if (route.build) {
        const query = new URLSearchParams();
        if (route.level) query.set("level", route.level);
        if (route.unit) query.set("unit", String(route.unit));
        const text = query.toString();
        return "#bench/build" + (text ? "?" + text : "");
    }
    if (!route.level) return "#practice";
    let hash = "#practice/" + encodeURIComponent(route.level);
    if (route.unit) hash += "/" + route.unit;
    if (route.exercise) hash += "/" + route.exercise;
    return hash;
}

function goBench(route) {
    const hash = benchRouteHash(route);
    if (location.hash !== hash) {
        location.hash = hash;
        return;
    }
    if (route.build) renderBench();
    else renderPractice();
}

/* 当前 hash 是否为题单路由 (#practice/assignments/{id})。题单打开期间
 * refreshOverview/setOverview 不得重绘目录页, 否则会清掉 app.assignment
 * 并把棋盘页切回级别选择 (答完一题就跳回初始界面的根源)。 */
function assignmentRoute() {
    const route = routeParts();
    return route.name === "practice" && route.rest[0] === "assignments" && route.rest[1]
        ? decodeURIComponent(route.rest[1]) : "";
}

function renderPractice() {
    if (assignmentRoute()) return;
    app.assignment = null;
    app.assignmentAnswered = null;
    if (app.overview) renderPracticeCatalog();
    renderPracticeAssignments();
}

/* 教练题单 (MC-18): 与主教练方案共用同一 assignment 记录与进度。 */
async function renderPracticeAssignments() {
    const box = $("practice-assignments");
    if (!box) return;
    let rows = [];
    try {
        rows = (await api("/coach/assignments")).assignments || [];
    } catch (error) {
        box.replaceChildren(node("p", "题单读取失败: " + error.message, "empty"));
        return;
    }
    if (!rows.length) {
        box.replaceChildren(node("p", "还没有教练题单。让主教练按日期给你安排几道题。", "empty"));
        return;
    }
    box.replaceChildren(...rows.map(row => {
        const progress = row.progress || {};
        const done = progress.answered || 0;
        const total = progress.total || (row.problem_ids || []).length;
        const line = node("div", null, "ws-task-line");
        line.append(node("span", (row.date || "") + " · " + (row.title || "教练题单") +
            " · " + done + "/" + total + " 题", "muted"));
        const open = node("button", done >= total && total ? "重练" : "打开题单",
            "button secondary compact");
        open.type = "button";
        open.onclick = () => {
            location.hash = "#practice/assignments/" + encodeURIComponent(row.assignment_id);
        };
        line.append(open);
        return line;
    }));
}

/* 打开一份题单: 在现有练习棋盘里按固定顺序逐题作答, 可从首个未答题接续。
 * 标题/进度文案由 renderPracticeCurrent 的题单分支统一维护 (翻题、答题后
 * 都会重算), 这里不再事后覆盖, 避免切下一题后文案变回单元口径。 */
async function openAssignment(assignmentId) {
    const packet = await api("/coach/assignments/" + encodeURIComponent(assignmentId));
    const assignment = packet.assignment;
    const perProblem = packet.progress?.per_problem || {};
    app.assignment = assignment;
    app.assignmentAnswered = new Set(Object.keys(perProblem));
    app.practiceUnit = {rank: "", unit: 0, topic: assignment.title || "教练题单"};
    app.exercises = (assignment.problem_ids || []).map((id, i) => ({no: i + 1, id}));
    const firstOpen = (assignment.problem_ids || []).findIndex(id => !perProblem[id]);
    const no = firstOpen >= 0 ? firstOpen + 1 : 1;
    showPracticeStep("board");
    await openExercise(no);
}

function renderBench(autoOpen = true) {
    if (!app.overview) return;
    if (app.benchMode === "build") renderBuilderCatalog();
    else renderEvaluation(autoOpen);
}

function renderEvaluation(autoOpen = true) {
    // 初始页只展示排行榜与测评入口; 报告在单独页面 (#bench/report/{id}) 打开, 不再自动弹出。
}

function showPracticeStep(step) {
    app.practiceStep = step;
    $("practice-step-level").hidden = step !== "level";
    $("practice-step-unit").hidden = step !== "unit";
    $("practice-step-exercise").hidden = step !== "exercises";
    $("practice-catalog").hidden = step === "board";
    $("practice-board").hidden = step !== "board";
}

function resetPracticeBoard() {
    app.question = null;
    app.solution = null;
    app.selection = null;
    app.answerFeedback = null;
    app.answerLocked = false;
    app.exerciseNo = 0;
    $("answer-feedback").hidden = true;
    renderQuestion();
}

function pickPracticeRank(rank) {
    goBench({level: rank});
}

function loadPracticeUnits(rank) {
    const revision = ++app.practiceRevision;
    $("practice-units").replaceChildren(node("p", "正在加载题型…", "empty"));
    $("practice-empty").hidden = true;
    return getUnits(rank).then(units => {
        if (revision !== app.practiceRevision || app.benchRoute.level !== rank) return;
        paintPracticeUnits(rank, units);
    });
}

function paintPracticeUnits(rank, units) {
    const total = units.reduce((sum, unit) => sum + unit.total, 0);
    const solved = units.reduce((sum, unit) => sum + unitProgress(unit).solved, 0);
    $("practice-unit-heading").textContent = rankLabel(rank) + " · " + units.length + " 个题型";
    $("practice-unit-progress").textContent = total ? "已做 " + solved + " / " + total + " 题" : "";
    $("practice-units").replaceChildren(...units.map(unit => unitCard(unit, false, "查看题目", unit =>
        goBench({level: rank, unit: unit.unit}))));
    $("practice-empty").hidden = Boolean(units.length);
    if (!units.length) $("practice-empty").textContent = "该级别暂未收录题型，可返回选择其他级别（新手推荐从「入门」开始）。";
    syncButtons();
}

function unitSetKey(rank, unit) {
    return rank + "::" + unit;
}

function getUnitSet(rank, unit) {
    const key = unitSetKey(rank, unit);
    if (!app.unitSetCache.has(key)) {
        app.unitSetCache.set(key, api("/unit-set?rank=" + encodeURIComponent(rank) + "&unit=" + unit)
            .catch(error => {
                app.unitSetCache.delete(key);
                throw error;
            }));
    }
    return app.unitSetCache.get(key);
}

function loadPracticeStep(rank, unit, exercise) {
    const revision = ++app.practiceRevision;
    return getUnitSet(rank, unit).then(data => {
        if (revision !== app.practiceRevision) return;
        app.practiceUnit = {rank: data.rank, unit: data.unit, topic: data.topic, total: data.total};
        app.exercises = data.exercises;
        paintPracticeExercises(data);
        const solved = data.exercises.filter(item => item.status === "correct").length;
        $("practice-exercise-heading").textContent = "第 " + data.unit + " 单元 · " + data.topic;
        $("practice-exercise-progress").textContent = "共 " + data.total + " 题 · 已做对 " + solved + " 题";
        $("practice-exercise-back").href = benchRouteHash({level: data.rank});
        if (!exercise) {
            showPracticeStep("exercises");
            resetPracticeBoard();
            return;
        }
        showPracticeStep("board");
        return openExercise(exercise);
    });
}

function paintPracticeExercises(data) {
    $("practice-exercises").replaceChildren(...data.exercises.map(item => exerciseCard(item, false,
        () => goBench({level: data.rank, unit: data.unit, exercise: item.no}))));
    syncButtons();
}

function exerciseCard(item, selected, action) {
    const card = node("button", null, "exercise-card");
    card.type = "button";
    card.dataset.exerciseNo = item.no;
    card.setAttribute("aria-pressed", String(selected));
    card.setAttribute("aria-label", "第 " + item.no + " 题" +
        (item.status ? "，" + statuses[item.status] : "") + (selected ? "，已勾选" : "") +
        (item.question ? "，" + item.question : ""));
    if (item.question) card.title = item.question;
    card.append(boardThumb(item.size, item.board));
    const label = node("span", null, "exercise-label");
    label.append(node("span", "第 " + item.no + " 题", "exercise-no"));
    if (item.status) {
        const mark = node("span", item.status === "correct" ? "✓" : "✗", "exercise-mark");
        mark.dataset.tone = item.status === "correct" ? "ok" : "bad";
        label.append(mark);
    }
    card.append(label);
    if (item.question) {
        const question = node("span", item.question, "exercise-q");
        question.title = item.question;
        card.append(question);
    }
    if (selected) card.append(node("span", "✓", "exercise-check"));
    card.onclick = action;
    return card;
}

function boardThumb(size, matrix) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 100 100");
    svg.setAttribute("class", "exercise-board");
    svg.setAttribute("aria-hidden", "true");
    const pad = 8, span = 100 - pad * 2, step = span / (size - 1);
    const shape = (name, attrs) => {
        const element = document.createElementNS("http://www.w3.org/2000/svg", name);
        for (const [key, value] of Object.entries(attrs)) element.setAttribute(key, value);
        svg.append(element);
        return element;
    };
    shape("rect", {x: 0, y: 0, width: 100, height: 100, rx: 5, fill: "#e3c391"});
    for (let i = 0; i < size; ++i) {
        const point = pad + i * step;
        shape("line", {x1: pad, y1: point, x2: 100 - pad, y2: point, stroke: "#8a6a45", "stroke-width": 0.7});
        shape("line", {x1: point, y1: pad, x2: point, y2: 100 - pad, stroke: "#8a6a45", "stroke-width": 0.7});
    }
    for (const [x, y] of starPoints(size)) {
        shape("circle", {cx: pad + x * step, cy: pad + y * step, r: 1.1, fill: "#6d5335"});
    }
    matrix.forEach((row, y) => row.forEach((value, x) => {
        if (!value) return;
        shape("circle", {cx: pad + x * step, cy: pad + y * step, r: Math.max(2.4, step * 0.46),
            fill: value === 1 ? "#23282b" : "#f6f3ea",
            stroke: value === 1 ? "#11160f" : "#b9b2a2", "stroke-width": 0.5});
    }));
    return svg;
}

function starPoints(size) {
    if (size === 9) return [[2, 2], [2, 6], [6, 2], [6, 6], [4, 4]];
    if (size === 13) return [[3, 3], [3, 9], [9, 3], [9, 9], [6, 6]];
    if (size === 19) return [[3, 3], [3, 9], [3, 15], [9, 3], [9, 9], [9, 15], [15, 3], [15, 9], [15, 15]];
    return [];
}

async function openExercise(no) {
    const unit = app.practiceUnit;
    const target = (app.exercises || []).find(item => item.no === no);
    if (!unit || !target) {
        resetPracticeBoard();
        return;
    }
    const request = ++app.questionRequest;
    app.exerciseNo = no;
    app.question = null;
    app.solution = null;
    app.selection = null;
    app.answerLocked = false;
    // 提交后 refreshOverview 会经 setOverview 重开本题: 同题时保留判分反馈,
    // 免得刚显示的「正确/错解」被重置隐藏 (反馈可见性修复)。
    const priorFeedback = app.answerFeedback && app.answerFeedback.id === target.id
        ? app.answerFeedback : null;
    if (!priorFeedback) app.answerFeedback = null;
    // 题单没有级别/单元路由, 返回练习目录页 (那里有教练题单列表与进度)。
    $("practice-board-back").href = app.assignment
        ? "#practice" : benchRouteHash({level: unit.rank, unit: unit.unit});
    $("answer-feedback").hidden = true;
    const question = await api("/question?id=" + encodeURIComponent(target.id));
    if (request !== app.questionRequest) return;
    app.question = question;
    // 答对后锁定本题 (不可重选重交); 答错保留反馈但可重新选点再交,
    // 解答变化改由「查看答案」打开。
    app.answerLocked = priorFeedback?.status === "correct" || target.status === "correct";
    app.solution = app.answerLocked && priorFeedback?.status === "correct"
        ? priorFeedback.solution || null : null;
    app.selection = null;
    renderQuestion();
    const feedback = $("answer-feedback");
    if (priorFeedback) {
        feedback.hidden = false;
        feedback.dataset.tone = priorFeedback.tone;
        feedback.textContent = priorFeedback.text;
    } else if (app.answerLocked) {
        feedback.hidden = false;
        feedback.dataset.tone = "info";
        feedback.textContent = "正确 · 本题已答对";
    }
    // 习题页内置教练: 绑定/恢复面板会话并冻结本题上下文 (不阻塞题目打开)。
    if (typeof ensurePracticeAgent === "function") {
        ensurePracticeAgent(request).catch(error => notice(error.message, true));
    }
}

function stepExercise(delta) {
    const list = app.exercises || [];
    const unit = app.practiceUnit;
    if (!unit) return;
    if (app.assignment) {
        // 题单内翻题不走单元路由, 直接在固定顺序里移动。
        const index = list.findIndex(item => item.no === app.exerciseNo);
        const target = list[index + delta];
        if (target) openExercise(target.no).catch(error => notice(error.message, true));
        return;
    }
    const index = list.findIndex(item => item.no === app.exerciseNo);
    const next = list[index + delta];
    if (!next) return;
    goBench({level: unit.rank, unit: unit.unit, exercise: next.no});
}

async function showAnswer() {
    if (!app.question) return;
    app.solution = await api("/solution", {id: app.question.id});
    renderQuestion();
    syncButtons();
}

function renderPracticeCurrent() {
    if (app.assignment) {
        const ids = app.assignment.problem_ids || [];
        const answered = app.assignmentAnswered?.size || 0;
        $("practice-current-title").textContent =
            app.assignment.title || "教练题单";
        $("practice-current-note").textContent =
            "题单进度 " + answered + "/" + ids.length +
            (app.exerciseNo ? " · 第 " + app.exerciseNo + " 题" : "") +
            (ids.length && answered >= ids.length ? " · 已完成全部题目" : "");
        return;
    }
    const unit = app.practiceUnit;
    if (!unit) {
        $("practice-current-title").textContent = "练习册";
        $("practice-current-note").textContent = "";
        return;
    }
    $("practice-current-title").textContent = app.question ? app.question.topic : unit.topic;
    $("practice-current-note").textContent = [rankLabel(unit.rank), "第 " + unit.unit + " 单元",
        app.exerciseNo ? "第 " + app.exerciseNo + " 题" : "共 " + unit.total + " 题"].join(" · ");
}

function renderBuilderLevels() {
    renderLevelGrid($("builder-levels"), app.builderRank, pickBuilderRank);
}

function showBuilderStep(step) {
    app.builderStep = step;
    $("builder-step-level").hidden = step !== "level";
    $("builder-step-unit").hidden = step !== "unit";
    $("builder-step-exercise").hidden = step !== "exercise";
    updateBuilderLinks();
}

function updateBuilderLinks() {
    $("builder-back").href = benchRouteHash({build: true});
    $("builder-exercise-back").href = benchRouteHash({build: true, level: app.builderRank});
}

function renderBuilderCatalog() {
    if (!app.overview) return;
    const route = app.benchRoute;
    const rank = route.level && levelCounts(route.level).total ? route.level : "";
    if (app.builderRank !== rank) {
        app.builderRank = rank;
        app.builderUnits = [];
        app.builderUnit = null;
        app.builderSet = null;
    }
    renderBuilderLevels();
    if (!rank) {
        showBuilderStep("level");
        return;
    }
    if (!app.builderUnits.length) loadBuilderUnits().catch(error => notice(error.message, true));
    if (!route.unit) {
        showBuilderStep("unit");
        if (app.builderUnits.length) paintBuilderUnits();
        return;
    }
    showBuilderStep("exercise");
    if (!app.builderUnit || app.builderUnit.unit !== route.unit) {
        app.builderUnit = {rank: rank, unit: route.unit};
        app.builderSet = null;
        $("builder-exercises").replaceChildren(node("p", "正在加载题目…", "empty"));
        loadBuilderExercises().catch(error => notice(error.message, true));
    } else if (app.builderSet) {
        paintBuilderExercises();
    }
}

function pickBuilderRank(rank) {
    goBench({build: true, level: rank});
}

function openBuilderUnit(unit) {
    goBench({build: true, level: app.builderRank, unit: unit.unit});
}

async function loadBuilderUnits() {
    const rank = app.builderRank;
    $("builder-units").replaceChildren(node("p", "正在加载题型…", "empty"));
    $("builder-empty").hidden = true;
    const units = await getUnits(rank);
    if (app.builderRank !== rank) return;
    app.builderUnits = units;
    paintBuilderUnits();
}

function paintBuilderUnits() {
    $("builder-unit-heading").textContent = app.builderRank ?
        rankLabel(app.builderRank) + " · 选择题型" : "选择题型";
    $("builder-units").replaceChildren(...app.builderUnits.map(unit => {
        const card = unitCard(unit, false, "选择题目", () => openBuilderUnit(unit));
        const chosen = app.builderSelection.size ? countSelectedInUnit(unit.rank, unit.unit) : 0;
        if (chosen) {
            const mark = node("span", "已选 " + chosen + " 题", "unit-command selected");
            card.append(mark);
        }
        return card;
    }));
    $("builder-empty").hidden = Boolean(app.builderUnits.length);
    if (!app.builderUnits.length) $("builder-empty").textContent = "该级别暂未收录测试集。";
    const total = app.builderUnits.reduce((sum, unit) => sum + unit.total, 0);
    const chosen = app.builderUnits.reduce((sum, unit) => sum + countSelectedInUnit(unit.rank, unit.unit), 0);
    $("builder-unit-progress").textContent = total ?
        "本题型共 " + total + " 题 · 已选 " + chosen + " 题" : "";
}

function countSelectedInUnit(rank, unit) {
    let count = 0;
    for (const item of app.builderSelection.values()) {
        if (item.rank === rank && item.unit === unit) ++count;
    }
    return count;
}

function loadBuilderExercises() {
    const unit = app.builderUnit;
    if (!unit) return Promise.resolve();
    return getUnitSet(unit.rank, unit.unit).then(data => {
        if (!app.builderUnit || app.builderUnit.unit !== unit.unit) return;
        app.builderSet = data;
        paintBuilderExercises();
    });
}

function paintBuilderExercises() {
    const data = app.builderSet;
    if (!data) return;
    $("builder-exercise-heading").textContent = rankLabel(data.rank) + " · 第 " + data.unit + " 单元 · " + data.topic;
    const chosen = data.exercises.filter(item => app.builderSelection.has(item.id)).length;
    $("builder-exercise-progress").textContent = "共 " + data.total + " 题 · 已选 " + chosen + " 题";
    $("builder-exercises").replaceChildren(...data.exercises.map(item => exerciseCard(item,
        app.builderSelection.has(item.id), () => toggleBuilderExercise(item))));
}

/* 建库操作会整片重绘题目网格 (paintBuilderExercises/renderBuilderSelection 用
 * replaceChildren): 被点击的按钮节点会被销毁, 浏览器把焦点丢回 body 且可能
 * 把视口跳回顶部; 已选面板又在目录上方, 增删题目会推动目录区位移。
 * 操作前记下 scrollY 与目录区在视口中的位置, 重绘后先还原 scrollY, 再按
 * 目录区位移补偿 (面板变高/变矮多少, 视口就跟多少), 并把焦点交还给同题
 * 的新卡片, 免得每点一次都要从页顶重新滚回目录。 */
function builderCaptureScroll() {
    const catalog = $("builder-catalog");
    return {scrollY: window.scrollY,
        catalogTop: catalog ? catalog.getBoundingClientRect().top : null};
}

function builderRestoreScroll(saved) {
    window.scrollTo(0, saved.scrollY);
    const catalog = $("builder-catalog");
    if (catalog && saved.catalogTop != null) {
        const delta = catalog.getBoundingClientRect().top - saved.catalogTop;
        if (delta) window.scrollTo(0, saved.scrollY + delta);
    }
}

function toggleBuilderExercise(item) {
    const data = app.builderSet;
    if (!data) return;
    const savedScroll = builderCaptureScroll();
    if (app.builderSelection.has(item.id)) {
        app.builderSelection.delete(item.id);
        app.builderCategories.delete(item.id);
    } else {
        app.builderSelection.set(item.id, {id: item.id, rank: data.rank, unit: data.unit,
            topic: data.topic, no: item.no, question: item.question || "",
            size: item.size || 0, board: item.board || null});
        if (!app.builderCategories.has(item.id)) app.builderCategories.set(item.id, data.topic);
    }
    app.selectedQuestions = new Set(app.builderSelection.keys());
    paintBuilderExercises();
    paintBuilderUnits();
    renderBuilderSelection();
    builderRestoreScroll(savedScroll);
    const card = $("builder-exercises").querySelector(
        '[data-exercise-no="' + item.no + '"]');
    if (card) card.focus();
}

function selectBuilderUnit(on) {
    const data = app.builderSet;
    if (!data) return;
    const savedScroll = builderCaptureScroll();
    for (const item of data.exercises) {
        if (on) {
            app.builderSelection.set(item.id, {id: item.id, rank: data.rank, unit: data.unit,
                topic: data.topic, no: item.no, question: item.question || "",
                size: item.size || 0, board: item.board || null});
            if (!app.builderCategories.has(item.id)) app.builderCategories.set(item.id, data.topic);
        } else {
            app.builderSelection.delete(item.id);
            app.builderCategories.delete(item.id);
        }
    }
    app.selectedQuestions = new Set(app.builderSelection.keys());
    paintBuilderExercises();
    paintBuilderUnits();
    renderBuilderSelection();
    builderRestoreScroll(savedScroll);
}

async function selectBuilderLevel(on) {
    const rank = app.builderRank;
    for (const unit of app.builderUnits) {
        const data = await getUnitSet(rank, unit.unit);
        for (const item of data.exercises) {
            if (on) {
                app.builderSelection.set(item.id, {id: item.id, rank: data.rank, unit: data.unit,
                    topic: data.topic, no: item.no, question: item.question || "",
                    size: item.size || 0, board: item.board || null});
                if (!app.builderCategories.has(item.id)) app.builderCategories.set(item.id, data.topic);
            } else {
                app.builderSelection.delete(item.id);
                app.builderCategories.delete(item.id);
            }
        }
    }
    if (app.builderRank !== rank) return;
    const savedScroll = builderCaptureScroll();
    app.selectedQuestions = new Set(app.builderSelection.keys());
    paintBuilderUnits();
    if (app.builderStep === "exercise") paintBuilderExercises();
    renderBuilderSelection();
    builderRestoreScroll(savedScroll);
}

function clearBuilderSelection() {
    const savedScroll = builderCaptureScroll();
    app.builderSelection.clear();
    app.builderCategories.clear();
    app.selectedQuestions.clear();
    paintBuilderUnits();
    if (app.builderStep === "exercise") paintBuilderExercises();
    renderBuilderSelection();
    builderRestoreScroll(savedScroll);
}

function builderSyncSelection() {
    const savedScroll = builderCaptureScroll();
    app.selectedQuestions = new Set(app.builderSelection.keys());
    paintBuilderUnits();
    if (app.builderStep === "exercise") paintBuilderExercises();
    renderBuilderSelection();
    builderRestoreScroll(savedScroll);
}

function renderBuilderSelection() {
    const items = [...app.builderSelection.values()];
    const cells = items.map((item, index) => {
        const cell = node("div", null, "builder-cell");
        if (item.board && item.size > 1) {
            cell.append(boardThumb(item.size, item.board));
        } else {
            cell.append(node("div", item.topic, "builder-thumb-empty"));
        }
        const meta = node("div", null, "builder-cell-meta-row");
        meta.append(node("span", (item.rank ? rankLabel(item.rank) + " · " : "") +
            item.topic + " · 第" + item.no + "题", "builder-cell-meta"));
        const remove = node("button", "×", "builder-row-remove");
        remove.type = "button";
        remove.setAttribute("aria-label", "移除第" + item.no + "题（" + item.topic + "）");
        remove.onclick = () => {
            app.builderSelection.delete(item.id);
            app.builderCategories.delete(item.id);
            builderSyncSelection();
            const buttons = $("builder-selection").querySelectorAll(".builder-row-remove");
            const target = buttons[Math.min(index, buttons.length - 1)];
            if (target) target.focus({preventScroll: true});
        };
        meta.append(remove);
        cell.append(meta);
        if (item.question) {
            const question = node("p", item.question, "builder-cell-q");
            question.title = item.question;
            cell.append(question);
        }
        const label = node("label", "用户分类", "builder-cell-label");
        const input = document.createElement("input");
        input.className = "builder-category-input";
        const written = (app.builderCategories.get(item.id) || "").trim();
        input.value = written && written !== item.topic ? written : "";
        input.maxLength = 40;
        input.placeholder = "留空按题型（" + item.topic + "）";
        input.setAttribute("aria-label", "第" + item.no + "题的用户分类，留空按题型计分");
        input.oninput = () => {
            app.builderCategories.set(item.id, input.value);
        };
        input.onkeydown = event => {
            if (event.key === "Enter") { event.preventDefault(); input.blur(); }
        };
        label.append(input);
        cell.append(label);
        return cell;
    });
    $("builder-selection").replaceChildren(...cells);
    $("builder-selection-empty").hidden = Boolean(cells.length);
    const topicCount = new Set(items.map(item => item.topic)).size;
    $("builder-selected").textContent = app.selectedQuestions.size ?
        "已选 " + app.selectedQuestions.size + " 题 · 跨 " + topicCount + " 个题型" : "已选 0 题";
    $("benchmark-save").disabled = !app.selectedQuestions.size;
}

function setBuilderModeUI() {
    const editing = Boolean(app.builderEditId);
    $("builder-title").textContent = editing ? "编辑公共基准题库" : "建立公共基准题库";
    $("benchmark-save").textContent = editing ? "保存为新题库版本" : "保存固定基准";
    const note = $("builder-mode-note");
    note.hidden = !editing;
    if (editing) {
        note.textContent = "正在编辑所选基准：保存会生成新题库版本，旧题库与历史报告保留不变。" +
            (app.builderMissing ?
                "该基准另有 " + app.builderMissing +
                " 题不在当前习题库中，未载入编辑器，保存新版本时将不包含这些题目（如需保留，请导出 JSON 修改分类后重新导入）。" : "");
    }
}

function resetBuilderState() {
    app.selectedQuestions = new Set();
    app.builderSelection.clear();
    app.builderCategories.clear();
    app.builderEditId = "";
    app.builderMissing = 0;
    app.builderUnits = [];
    app.builderRank = "";
    app.builderUnit = null;
    app.builderSet = null;
    app.builderStep = "level";
    $("benchmark-form").reset();
    $("builder-error").hidden = true;
    $("builder-units").replaceChildren();
    $("builder-exercises").replaceChildren();
    $("builder-empty").hidden = true;
    renderBuilderLevels();
    showBuilderStep("level");
    renderBuilderSelection();
    setBuilderModeUI();
}

function openBenchmarkBuilder() {
    goBench({build: true});
}

async function openBenchmarkEditor() {
    const id = $("benchmark-select").value;
    if (!id) return;
    const packet = await api("/benchmarks/" + encodeURIComponent(id));
    if (!location.hash.startsWith("#bench/build")) location.hash = "#bench/build";
    await new Promise(resolve => {
        const t0 = Date.now();
        const tick = () => {
            if (app.benchMode === "build" || Date.now() - t0 > 3000) resolve();
            else setTimeout(tick, 50);
        };
        tick();
    });
    resetBuilderState();
    app.builderEditId = id;
    let missing = 0;
    packet.problems.forEach((problem, index) => {
        if (!problem.in_catalog) { ++missing; return; }
        app.builderSelection.set(problem.id, {id: problem.id, rank: problem.rank || "",
            unit: 0, topic: problem.topic, no: index + 1, question: problem.question,
            size: problem.size || 0, board: problem.board || null});
        app.builderCategories.set(problem.id, problem.category || problem.topic);
    });
    app.selectedQuestions = new Set(app.builderSelection.keys());
    app.builderMissing = missing;
    $("benchmark-name").value = packet.name;
    $("benchmark-note").value = packet.description || "";
    renderBuilderSelection();
    setBuilderModeUI();
}

async function importBenchmark(file) {
    if (file.size > 3_800_000) throw new Error("题库文件超过 3.8 MB");
    let packet;
    try { packet = JSON.parse(await file.text()); } catch { throw new Error("题库文件需要是有效的 JSON"); }
    const saved = await api("/benchmarks", {definition: packet});
    localStorage.setItem("go-studio-benchmark", saved.id);
    await refreshOverview();
    notice("已导入 " + saved.name + " · " + saved.total + " 题");
}

function setOverview(data) {
    app.overview = data;
    if (document.activeElement !== $("pref-identity")) {
        $("pref-identity").value = data.identity || "";
    }
    $("pref-knowledge-graph").checked = Boolean(data.knowledge_graph_enabled);
    renderContextSettings(data.context_settings);
    renderModelButtons();
    replaceOptions($("benchmark-select"), (data.benchmarks || []).map(item =>
        [item.id, item.name + " · " + item.total + " 题"]));
    const savedBenchmark = localStorage.getItem("go-studio-benchmark");
    if (savedBenchmark && data.benchmarks?.some(item => item.id === savedBenchmark)) {
        $("benchmark-select").value = savedBenchmark;
    }
    renderBenchmarkSelection();
    const active = (data.models || []).find(entry => entry.id === data.model_config.model);
    setConnection("key-status", (active?.provider_name || "模型") + " · " +
        (data.provider_ready ? "已配置" : "待接入"), data.provider_ready);
    setConnection("engine-status", "KataGo · " + (data.katago ? "可用" : "未启用"), data.katago);
    $("settings-engine-state").textContent = data.katago ?
        "本地引擎已可用，可在人机对局和复盘中调用。" :
        "本地引擎未启用：按下面 4 步在项目根目录的 llmboard.json 里配置 KataGo 并重启本地服务。";
    $("settings-engine-steps").hidden = Boolean(data.katago);
    renderProviders(data.providers || []);
    renderCoachHint();
    for (const id of ["records-comment-engine", "match-comment-engine"]) {
        $(id).disabled = !data.katago;
        if (!data.katago) $(id).checked = false;
    }
    $("catalog-total").textContent = data.total.toLocaleString() + " 道习题";
    // 只重绘当前所在的那个视图, 免得在练习页触发测评报告的打开。
    // 题单棋盘页不重绘目录: renderPractice 会清题单状态并切回级别选择。
    if (app.view === "practice" && !app.assignment && !assignmentRoute()) renderPractice();
    else if (app.view === "bench") renderBench();
    const reports = $("report-list");
    reports.replaceChildren(...data.reports.map(report => {
        const row = node("div", null, "report-record-row");
        const del = node("button", "删除", "button secondary compact danger report-delete-btn");
        del.type = "button";
        del.title = "删除这份评测结果";
        del.setAttribute("aria-label", "删除 " + report.model + " 的评测结果");
        del.onclick = () => armDelete(del, () => deleteReport(report.id),
            report.model + " 的测评报告");
        row.append(record(report.model + " · " +
            (effortLabels[report.model_config?.effort] || "旧测评") + " · " + dateText(report.created),
            report.correct + "/" + report.total, () => openReport(report.id)), del);
        return row;
    }));
    if (!reports.childNodes.length) reports.append(node("p", "暂无测评报告。", "empty"));
    renderTraining(data.training);
    syncButtons();
}

function refreshOverview() {
    return api().then(setOverview);
}

function dateText(date) {
    return new Date(date).toLocaleString("zh-CN", {month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit"});
}

function rankLabel(value) {
    if (value === "starter") return "入门";
    if (value.endsWith("k")) return value.slice(0, -1) + "级";
    const number = Number.parseFloat(value);
    return Number.isInteger(number) ? number + "段" : "准" + (number + 0.5) + "段";
}

// 这盘有没有真人棋手: 有才谈得上认输, 全是模型/引擎就只能终止。
function matchHasHuman(match) {
    return Boolean(match) && ["b", "w"].some(color => match.actors?.[color] === "human");
}

function renderMatch() {
    const match = app.match;
    const size = match?.state.size || Number($("match-size").value);
    const state = match?.state;
    const ownershipKey = match ? match.id + ":" + state.move_number : "";
    if (ownershipKey !== app.ownershipKey) {
        app.ownershipKey = ownershipKey;
        app.ownership = null;
        app.ownershipNote = "";
    }
    const humanTurn = state?.can_play && match.actors[state.turn] === "human";
    matchBoard.render(state, {size, playable: humanTurn && !app.matchBusy, ownership: app.ownership});
    $("match-title").textContent = match?.title || "棋盘";
    $("match-size-badge").textContent = size + " × " + size;
    $("match-subtitle").textContent = state ?
        (state.game_over ? "第 " + state.move_number + " 手 · 对局结束" :
            "第 " + state.move_number + " 手 · 黑提 " + state.captures.black + " · 白提 " + state.captures.white) :
        "选择棋手与棋盘尺寸后开局";
    $("match-status").textContent = state?.game_over ?
        "对局结束" + (state.game_info.RE ? " · " + resultName(state.game_info.RE) : "") : state ?
            colors[state.turn] + "方行棋" + (match.ai_thinking ? " · KataGo 思考中" : "") : "等待开局";
    $("turn-stone").className = "stone " + (state?.turn === "w" ? "white" : "black");
    $("pass").disabled = !humanTurn || app.matchBusy;
    $("match-controls").hidden = !match;
    $("match-comment-panel").hidden = !match;
    $("match-sgf").hidden = !match;
    $("match-result").hidden = !state?.game_over;
    $("match-result").textContent = state?.game_over ?
        "对局结束 · " + (state.game_info.RE ? resultName(state.game_info.RE) : "已结束") : "";
    $("match-new").hidden = !state?.game_over;
    $("ownership-toggle").setAttribute("aria-pressed", String(Boolean(app.ownership)));
    $("ownership-note").hidden = !app.ownershipNote;
    $("ownership-note").textContent = app.ownershipNote;
    const hasHuman = matchHasHuman(match);
    if (match) {
        $("resign-open").textContent = hasHuman ? "认输" : "终止对局";
        $("resign-open").dataset.mode = hasHuman ? "resign" : "terminate";
    }
    if (!match || state?.game_over) {
        $("resign-choice").hidden = true;
        $("terminate-choice").hidden = true;
    }
    syncButtons();
    matchCommentPanel.sync();
    if (!match) return;
    $("match-sgf").href = "/g/" + encodeURIComponent(match.id) + "/api/sgf";
    $("match-sgf").download = match.id + ".sgf";
    if (match.nigiri) {
        const nigiri = match.nigiri;
        $("match-subtitle").textContent += " · 猜先 " + nigiri.player_a + "猜" +
            (nigiri.guess === "odd" ? "单" : "双") + "，得 " + nigiri.stones + " 子（" +
            (nigiri.parity === "odd" ? "单" : "双") + "）";
    }
    $("match-actors").replaceChildren(...["b", "w"].map(color => {
        const row = node("p", null, "actor");
        const config = match.models?.[color] || match.model_config;
        const name = match.actors[color] === "model"
            ? modelLabel(config?.model) + (config?.effort ? " · " + (effortShortLabels[config.effort] || config.effort) : "")
            : actors[match.actors[color]];
        row.append(node("span", null, "stone " + (color === "b" ? "black" : "white")),
            node("span", colors[color] + "方"), node("strong", name));
        return row;
    }));
    const convs = match.conversations || {};
    $("match-conversations").textContent = ["b", "w"].map(color => {
        const row = convs[color];
        return colors[color] + " " + (row
            ? row.turns + " 轮 · " + (Math.round(row.tokens / 100) / 10) + "k tokens" +
              (row.resets ? " · 压缩 " + row.resets + " 次" : "")
            : "0 轮");
    }).join("　");
    renderMemory(convs);
    const activity = match.activity;
    const running = activity?.status === "running";
    $("automation").hidden = !Object.values(match.actors).includes("model") || state.game_over;
    $("auto-start").hidden = running;
    $("auto-pause").hidden = !running;
    $("auto-status").textContent = activity ? [activity.done + " / " + activity.limit + " 手", activity.message].filter(Boolean).join(" · ") : "";
    const reasoning = (activity?.reasoning || "").trim();
    $("auto-reasoning").hidden = !reasoning;
    $("auto-reasoning-text").textContent = reasoning;
    $("auto-reasoning-size").textContent = reasoning ? reasoning.length + " 字" : "";
    if (running && reasoning) $("auto-reasoning").open = true;
    $("harness-open").hidden = !Object.values(match.actors).includes("harness") || state.game_over;
    $("engine-error").hidden = !match.ai_error;
    $("engine-error").firstElementChild.textContent = match.ai_error || "";
}

async function openMatch(id) {
    const request = ++app.matchRequest;
    const match = await api(gameRoute(id));
    if (request === app.matchRequest) {
        app.match = match;
        localStorage.setItem("go-studio-match", id);
        renderMatch();
    }
}

async function play(coord) {
    if (!app.match || app.matchBusy) return;
    const match = app.match;
    ++app.matchRequest;
    app.matchBusy = true;
    renderMatch();
    notice();
    try {
        const update = await api(gameRoute(match.id) + "/play", {coord, version: match.state.version});
        if (app.match?.id === match.id) app.match = update;
    } catch (error) {
        notice(error.message, true);
    } finally {
        app.matchBusy = false;
        renderMatch();
    }
}

function resultName(result) {
    if (!result) return "";
    if (result === "0" || String(result).toLowerCase() === "draw") return "和棋";
    if (/^(void|abort)$/i.test(String(result))) return "中止";
    const parts = /^([BW])\+(R|T|\d+(?:\.\d+)?)$/.exec(result);
    if (!parts) return result;
    const side = parts[1] === "B" ? "黑" : "白";
    if (parts[2] === "R") return side + "中盘胜";
    if (parts[2] === "T") return side + "超时胜";
    return side + "胜 " + parts[2] + " 目";
}

function gamePath(id) {
    return "/games/" + encodeURIComponent(id);
}

// -- 对局大厅 ---------------------------------------------------------
async function loadLobby() {
    const request = ++app.gamesRequest;
    const data = await api("/games");
    if (request !== app.gamesRequest) return;
    app.games = data.games.filter(game => game.status !== "finished");
    renderLobby();
}

function renderLobby() {
    const list = $("match-list");
    $("match-count").textContent = app.games.length + " 盘";
    if (!app.games.length) {
        list.replaceChildren(node("p", "还没有进行中的对局，用右侧的入口开一盘。", "empty"));
        return;
    }
    list.replaceChildren(...app.games.map(lobbyRow));
}

function lobbyRow(game) {
    const row = node("div", null, "lobby-row");
    const main = node("div", null, "lobby-main");
    main.append(node("strong", game.title || "未命名对局"),
        node("p", [game.black || "（未署名）", "vs", game.white || "（未署名）",
            game.move_number + " 手", game.size + " 路"].join(" · "), "muted"));
    const actions = node("div", null, "actions");
    const enter = node("button", "进入对局", "button secondary compact");
    enter.type = "button";
    enter.onclick = () => { location.hash = "#match/" + encodeURIComponent(game.id); };
    const rename = node("button", "改名", "button secondary compact");
    rename.type = "button";
    rename.onclick = async () => {
        const title = window.prompt("对局名称", game.title || "");
        if (title == null) return;
        await api(gamePath(game.id) + "/rename", {title});
        notice("已改名");
        await loadLobby();
        await refreshOverview();
    };
    const remove = node("button", "删除", "button secondary compact danger");
    remove.type = "button";
    remove.onclick = () => {
        if (!remove.dataset.armed) {
            remove.dataset.armed = "true";
            remove.textContent = "确认删除";
            setTimeout(() => {
                delete remove.dataset.armed;
                remove.textContent = "删除";
            }, 4000);
            return;
        }
        busy(remove, async () => {
            await api(gamePath(game.id) + "/remove", {});
            notice("已删除 " + game.title);
            if (app.match?.id === game.id) app.match = null;
            await loadLobby();
            await refreshOverview();
        });
    };
    actions.append(enter, rename, remove);
    row.append(main, actions);
    return row;
}

async function enterGame(id) {
    if (!id) {
        location.hash = "#match";
        return;
    }
    if (app.match?.id === id) {
        renderMatch();
        return;
    }
    try {
        await openMatch(id);
    } catch (error) {
        notice(error.message, true);
        location.hash = "#match";
    }
}

// -- 形势判断 / 认输 / 点目 --------------------------------------------
// -- 我的棋谱 ---------------------------------------------------------
const gradeOrder = ["perfect", "great", "good", "bad"];

function recordsFilters() {
    return {
        scope: app.recordsScope || "mine",
        platform: $("records-platform").value,
        my_color: $("records-color").value,
        account: $("records-account").value.trim(),
        q: $("records-search").value.trim(),
        analyzed: app.recordsAnalyzed || ""
    };
}

function recordsQuery() {
    const params = new URLSearchParams();
    for (const [key, value] of Object.entries(recordsFilters())) {
        if (value) params.set(key, value);
    }
    return params.toString();
}

async function loadRecords() {
    const request = ++app.recordsRequest;
    const query = recordsQuery();
    const [listing, stats] = await Promise.all([
        api("/records" + (query ? "?" + query : "")),
        api("/records-stats" + (query ? "?" + query : ""))
    ]);
    if (request !== app.recordsRequest) return;
    app.records = listing.records;
    app.recordsTotal = listing.total;
    app.recordsStats = stats;
    replaceOptions($("records-platform"), [["", "全部平台"], ...listing.platforms.map(name => [name, name])]);
    // 只有一个选项时下拉不可交互 (没有可筛的平台), 避免误以为空坏了。
    $("records-platform").disabled = listing.platforms.length < 1;
    renderRecords();
    renderRecordsMetrics();
}

function rateText(value) {
    return typeof value === "number" ? Math.round(value * 100) + "%" : "—";
}

function dropText(value) {
    return typeof value === "number" ? value.toFixed(2) : "—";
}

function renderRecordsMetrics() {
    const stats = app.recordsStats;
    if (!stats) return;
    const gradeNames = {perfect: "Perfect 优", great: "Great 好", good: "Good 可", bad: "Bad 差"};
    const cards = [
        ["棋谱", stats.records + " 盘", "当前筛选范围内的棋谱数"],
        ["已复盘", stats.analyzed + " 盘", "已用 KataGo 逐手分析的棋谱数"],
        ["一选率", rateText(stats.top1_rate), "你的落子与 KataGo 首选着法一致的比例"],
        ["三选率", rateText(stats.top3_rate), "你的落子进入 KataGo 前三候选的比例"],
        ["单手平均下降目差", stats.avg_score_drop == null ? "—" : stats.avg_score_drop.toFixed(2),
            "平均每下一步比最佳着法多亏的目数，越小越好"],
        ["评级分布（优/好/可/差）", gradeOrder.map(grade => stats.grades[grade]).join(" / "),
            "每手棋的评级：Perfect 优、Great 好、Good 可、Bad 差（顺序同为优/好/可/差）"]
    ];
    $("records-metrics").replaceChildren(...cards.map(([label, value, title]) => {
        const card = node("div", null, "panel metric");
        const head = node("p", label);
        head.title = title;
        card.append(head, node("strong", value));
        card.title = title;
        return card;
    }));
}

function recordSideCell(row, color) {
    const cell = node("td", null, "col-side");
    const box = node("div", null, "record-side");
    box.append(node("span", null, "stone " + (color === "b" ? "black" : "white")));
    const who = node("div", null, "who");
    who.append(node("span", (color === "b" ? row.black : row.white) || "（未署名）", "name"));
    const account = color === "b" ? row.black_id : row.white_id;
    if (account) who.append(node("span", account, "acct"));
    box.append(who);
    if (row.my_color === color) box.append(node("span", "我", "me-mark"));
    cell.append(box);
    return cell;
}

async function markOwner(id, patch) {
    await api("/records/meta", {id, ...patch});
    await loadRecords();
}

function ownerCell(row) {
    const cell = node("td", null, "col-owner");
    if (row.owner === "mine") {
        cell.append(node("span", "我下的", "game-badge live"));
        return cell;
    }
    if (row.owner === "other") {
        cell.append(node("span", "非本人", "game-badge done"));
        return cell;
    }
    const box = node("div", null, "owner-ask");
    for (const [label, color] of [["我执黑", "b"], ["我执白", "w"]]) {
        const button = node("button", label, "button secondary compact tiny");
        button.type = "button";
        button.onclick = () => busy(button, () => markOwner(row.id, {mine: "1", my_color: color}));
        box.append(button);
    }
    const no = node("button", "不是我", "button secondary compact tiny");
    no.type = "button";
    no.onclick = () => busy(no, () => markOwner(row.id, {mine: "0"}));
    box.append(no);
    cell.append(box);
    return cell;
}

function recordState(row) {
    if (row.analyzed) return ["已复盘", "live"];
    if (row.stale) return ["需重算", "warn"];
    return ["未复盘", "done"];
}

function recordActions(row) {
    const box = node("div", null, "row-actions");
    const open = node("button", "查看复盘", "button secondary compact");
    open.type = "button";
    open.onclick = () => busy(open, () => openRecord(row.id));
    box.append(open);
    const analyze = node("button", row.analyzed ? "重新复盘" : "复盘", "button secondary compact");
    analyze.type = "button";
    analyze.onclick = () => busy(analyze, () => startRecordsJob([row.id]));
    box.append(analyze);
    if (row.source === "upload") {
        const remove = node("button", "删除", "button secondary compact danger");
        remove.type = "button";
        remove.onclick = () => armDelete(remove, async () => {
            await api("/records/remove", {id: row.id});
            notice("已删除 " + row.title);
            await loadRecords();
        }, row.title || "这份棋谱");
        box.append(remove);
    }
    return box;
}

function recordRow(row) {
    const tr = node("tr", null, "record-row");
    tr.dataset.id = row.id;

    const name = node("td", null, "col-name");
    const head = node("div", null, "record-name");
    head.append(node("span", row.title || "（未命名）", "name"));
    if (row.source === "upload") head.append(node("span", "上传", "tag mini"));
    name.append(head);
    const sub = node("div", null, "record-sub");
    sub.append(node("span", row.platform
        ? row.platform + (row.platform_id ? " · " + row.platform_id : "")
        : "未关联平台"));
    if (row.note) sub.append(node("span", row.note, "note"));
    name.append(sub);

    tr.append(name, recordSideCell(row, "b"), recordSideCell(row, "w"),
        node("td", resultName(row.result) || "—", "col-result"),
        node("td", row.moves + " 手 · " + row.size + " 路", "num col-moves"),
        node("td", row.date || "—", "col-date"));

    const [label, tone] = recordState(row);
    const state = node("td", null, "col-state");
    state.append(node("span", label, "game-badge " + tone));
    const actions = node("td", null, "col-actions");
    actions.append(recordActions(row));
    tr.append(ownerCell(row), state, actions);

    tr.onclick = event => {
        if (event.target.closest("button")) return;
        openRecord(row.id).catch(error => notice(error.message, true));
    };
    return tr;
}

function renderRecords() {
    const body = $("records-grid");
    if (!app.records.length) {
        const tr = node("tr");
        const cell = node("td", null, "empty");
        cell.colSpan = 9;
        // 空状态先说清是哪种空: 有筛选时报当前条件 (不误导成「棋谱丢了」),
        // 无筛选且在「我下的」时才提示认领; 真没有棋谱时才提示上传。
        const filters = recordsFilters();
        const active = [];
        if (filters.platform) active.push("平台「" + filters.platform + "」");
        if (filters.my_color) active.push(filters.my_color === "b" ? "我执黑" : "我执白");
        if (filters.account) active.push("账号/棋手「" + filters.account + "」");
        if (filters.q) active.push("关键词「" + filters.q + "」");
        if (filters.analyzed) active.push(filters.analyzed === "1" ? "已复盘" : "未复盘");
        const setScope = scope => {
            app.recordsScope = scope;
            for (const item of all("[data-records-scope]")) {
                item.setAttribute("aria-pressed", String(item.dataset.recordsScope === scope));
            }
        };
        const clearFilters = () => {
            $("records-platform").value = "";
            $("records-color").value = "";
            $("records-account").value = "";
            $("records-search").value = "";
            app.recordsAnalyzed = "";
            for (const item of all("[data-records-analyzed]")) {
                item.setAttribute("aria-pressed", String(!item.dataset.recordsAnalyzed));
            }
            setScope("all");
            loadRecords().catch(error => notice(error.message, true));
        };
        if (active.length) {
            cell.append(node("p", "没有符合当前筛选的棋谱（已筛选：" + active.join("、") + "）。棋谱本身还在，换个条件就能看到。"));
            const clear = node("button", "清除筛选，查看全部", "button secondary compact");
            clear.type = "button";
            clear.onclick = clearFilters;
            cell.append(clear);
        } else if (app.recordsScope === "mine") {
            cell.append(node("p", "当前「我下的」范围内还没有确认属于你的棋谱（不代表棋谱不存在，可能只是还没认领）。"));
            cell.append(node("p", "两种认领方式：在「全部棋谱」里点「我执黑 / 我执白」；或到 设置 › 通用设置 填「我的棋手名」，名字对上的棋谱会自动归位。"));
            const jump = node("button", "查看全部对局", "button secondary compact");
            jump.type = "button";
            jump.onclick = () => {
                setScope("all");
                loadRecords().catch(error => notice(error.message, true));
            };
            const toIdentity = node("button", "去填我的棋手名", "button secondary compact");
            toIdentity.type = "button";
            toIdentity.onclick = () => {
                location.hash = "#settings/general";
                setTimeout(() => $("pref-identity").focus(), 60);
            };
            cell.append(jump, toIdentity);
        } else {
            cell.append(node("p", "还没有棋谱。上传一份 SGF（通用棋谱文件），或者在对局里下完一盘。"));
        }
        tr.append(cell);
        body.replaceChildren(tr);
        return;
    }
    body.replaceChildren(...app.records.map(recordRow));
}

async function uploadRecord(file) {
    const text = await file.text();
    const record = await api("/records/upload", {text, filename: file.name});
    notice("已上传 " + record.title + "；在列表里确认归属后才计入「我下的」");
    app.recordsScope = "all";
    for (const item of all("[data-records-scope]")) {
        item.setAttribute("aria-pressed", String(item.dataset.recordsScope === "all"));
    }
    await loadRecords();
}

async function startRecordsJob(ids) {
    if (!ids) {
        ids = app.records.filter(row => !row.analyzed).map(row => row.id);
        if (!ids.length) throw new Error("当前列表里没有未复盘的棋谱");
    }
    const job = await api("/records/analyze", {ids, visits: 200});
    app.recordsJob = job.job;
    renderRecordsJob();
    pollRecordsJob();
}

function renderRecordsJob() {
    const box = $("records-job");
    const job = app.recordsJobState;
    box.hidden = !job || job.status !== "running";
    if (box.hidden) return;
    const moves = job.turns_total ? "（" + job.turns_done + " / " + job.turns_total + " 手）" : "";
    $("records-job-text").textContent = "正在复盘 " + (job.done + 1) + " / " + job.total + " 盘" + moves;
    const progress = $("records-job-progress");
    progress.max = Math.max(1, job.total);
    progress.value = job.done;
}

async function pollRecordsJob() {
    const id = app.recordsJob;
    if (!id) return;
    try {
        const job = await api("/records-jobs/" + encodeURIComponent(id));
        if (app.recordsJob !== id) return;
        app.recordsJobState = job;
        renderRecordsJob();
        if (job.status === "running") {
            setTimeout(pollRecordsJob, 1000);
            return;
        }
        app.recordsJob = null;
        app.recordsJobState = null;
        renderRecordsJob();
        if (job.error) notice("部分棋谱复盘失败：" + job.error, true);
        else notice("复盘完成。");
        await loadRecords();
        if (app.recordsDetail) await openRecord(app.recordsDetail.id);
    } catch (error) {
        app.recordsJob = null;
        renderRecordsJob();
        notice(error.message, true);
    }
}

async function openRecord(id, navigate = true) {
    if (navigate) {
        const hash = "#records/" + encodeURIComponent(id);
        if (location.hash !== hash) {
            location.hash = hash;   // 交给 showView 统一加载, 刷新后仍停在这盘
            return;
        }
    }
    const data = await api("/records/" + encodeURIComponent(id));
    app.recordsDetail = data;
    app.recordsView = {state: null, latest: null, request: (app.recordsView?.request || 0) + 1};
    exitTrial();
    clearRecordsOwnership();
    app.recordsCandidates = null;
    app.recordsPv = null;
    app.recordsAnalysis = {};
    app.recordsComments = {};
    recordsCommentPanel.reset();
    $("records-list-pane").hidden = true;
    $("records-detail-pane").hidden = false;
    renderRecordDetail();
    loadRecordBoard(id).catch(error => notice(error.message, true));
}

function closeRecord(navigate = true) {
    exitTrial();
    clearRecordsOwnership();
    app.recordsDetail = null;
    recordsCommentPanel.reset();
    app.recordsView = {state: null, latest: null, request: 0};
    $("records-detail-pane").hidden = true;
    $("records-list-pane").hidden = false;
    $("crumb").textContent = views.records;
    if (navigate && location.hash.startsWith("#records/")) {
        location.hash = "#records";
        return;
    }
    window.scrollTo(0, 0);
}

function renderRecordDetail() {
    const row = app.recordsDetail;
    if (!row) return;
    $("records-detail-title").textContent = row.title;
    $("crumb").textContent = "我的棋谱 / " + row.title;
    const parts = [row.black || "（未署名）", "vs", row.white || "（未署名）", "共 " + row.moves + " 手",
        row.date || "", resultName(row.result), row.mine ? "" : "非本人对局"].filter(Boolean);
    $("records-detail-meta").textContent = parts.join(" · ");
    $("records-engine").textContent = row.analyzed
        ? [row.engine, row.visits ? row.visits + " visits" : "", row.analyzed_at].filter(Boolean).join(" · ")
        : (row.stale ? "棋谱已变化，需要重新复盘。" : "尚未复盘。");
    renderRecordSides();
    renderRecordCurves();
}

function renderRecordSides() {
    const review = app.recordsDetail?.review;
    const box = $("records-sides");
    if (!box) return;
    const rows = [["手数", "moves", value => value || "—"], ["Perfect", "perfect", value => value || "—"],
        ["Great", "great", value => value || "—"], ["Good", "good", value => value || "—"],
        ["Bad", "bad", value => value || "—"], ["一选率", "top1_rate", rateText],
        ["三选率", "top3_rate", rateText], ["平均丢目", "avg_score_drop", dropText]];
    box.replaceChildren(...rows.map(([label, key, format]) => {
        const tile = node("div", null, "side-metric");
        tile.append(node("p", label, "side-metric-label"));
        for (const [color, name] of [["b", "黑"], ["w", "白"]]) {
            const side = (review?.sides || {})[color];
            const line = node("div", null, "side-metric-row");
            line.append(node("i", null, "stone " + (color === "b" ? "black" : "white")),
                node("span", name), node("strong", side ? format(side[key]) : "—"));
            tile.append(line);
        }
        return tile;
    }));
}

function drawDualCurve(canvas, series, options) {
    const ctx = canvas.getContext("2d");
    const width = canvas.width;
    const height = canvas.height;
    ctx.clearRect(0, 0, width, height);
    const left = 44;
    const right = width - 44;
    const top = 14;
    const bottom = height - 26;
    const count = options.count || 1;
    const px = index => count < 2 ? left : left + (right - left) * index / (count - 1);
    ctx.font = "12px sans-serif";
    ctx.lineWidth = 1;
    // 左右两套刻度：左轴胜率，右轴目差
    for (const item of series) {
        ctx.strokeStyle = "#e3e5da";
        for (const tick of item.ticks) {
            const py = Math.round(item.y(tick.value)) + .5;
            ctx.beginPath();
            ctx.moveTo(left, py);
            ctx.lineTo(right, py);
            ctx.stroke();
            ctx.fillStyle = item.color;
            ctx.textAlign = item.axis === "right" ? "left" : "right";
            ctx.fillText(tick.label, item.axis === "right" ? right + 6 : left - 6, py + 4);
        }
    }
    ctx.textAlign = "left";
    for (const item of series) {
        const usable = item.points.filter(point => typeof point.value === "number");
        if (usable.length < 2) continue;
        ctx.strokeStyle = item.color;
        ctx.lineWidth = 2;
        ctx.beginPath();
        usable.forEach((point, index) => {
            if (index) ctx.lineTo(px(point.index), item.y(point.value));
            else ctx.moveTo(px(point.index), item.y(point.value));
        });
        ctx.stroke();
    }
    for (const point of options.flags || []) {
        const item = series[0];
        const value = item.points[point]?.value;
        if (typeof value !== "number") continue;
        ctx.fillStyle = "#883d32";
        ctx.beginPath();
        ctx.arc(px(point), item.y(value), 3.2, 0, 2 * Math.PI);
        ctx.fill();
    }
    ctx.fillStyle = "#58645c";
    ctx.fillText("1", left, height - 8);
    ctx.fillText(String(count), right - 12, height - 8);
    if (!(options.flags || []).length && series.every(item => item.points.every(p => typeof p.value !== "number"))) {
        ctx.fillText(options.empty || "暂无数据", left + 8, top + 18);
    }
}

function renderRecordCurves() {
    const review = app.recordsDetail?.review;
    const curve = review?.curve || [];
    const badTurns = (review?.moves || []).filter(row => row.grade === "bad").map(row => row.n);
    const canvas = $("records-chart");
    if (!canvas) return;
    if (!curve.length) {
        const ctx = canvas.getContext("2d");
        ctx.clearRect(0, 0, canvas.width, canvas.height);
        ctx.fillStyle = "#58645c";
        ctx.font = "12px sans-serif";
        ctx.fillText("复盘后显示走势", 52, 32);
        return;
    }
    const leads = curve.map(point => point.black_score_lead).filter(value => typeof value === "number");
    const span = Math.max(5, Math.ceil(Math.max(...leads.map(Math.abs), 1)));
    const box = (min, max) => value => 14 + (canvas.height - 40) * (1 - (value - min) / (max - min));
    drawDualCurve(canvas, [
        {axis: "left", color: "#2f6f8f", y: box(0, 1), ticks: [0, .5, 1].map(v => ({value: v, label: Math.round(v * 100) + "%"})),
         points: curve.map((point, index) => ({index, value: point.black_winrate}))},
        {axis: "right", color: "#b08a2e", y: box(-span, span), ticks: [-span, 0, span].map(v => ({value: v, label: (v > 0 ? "+" : "") + v})),
         points: curve.map((point, index) => ({index, value: point.black_score_lead}))},
    ], {count: curve.length, flags: badTurns, empty: "复盘后显示走势"});
    canvas.dataset.curve = JSON.stringify(curve.map(point => point.black_winrate));
}

async function loadRecordBoard(id) {
    const view = app.recordsView = {state: null, latest: null, request: (app.recordsView?.request || 0) + 1};
    const state = await api("/record-position/" + encodeURIComponent(id));
    if (!app.recordsDetail || app.recordsDetail.id !== id) return;
    view.state = state;
    view.latest = state;
    renderRecordBoard();
}

async function loadRecordCandidates(node) {
    const row = app.recordsDetail;
    if (!row) return;
    const review = row.review;
    const stored = review?.moves?.[node]?.top;
    if (stored?.length) {
        app.recordsCandidates = {node, rows: stored, source: "review"};
        renderCandidates();
        return;
    }
    const cached = app.recordsAnalysis[node];
    if (cached) {
        app.recordsCandidates = {node, ...cached};
        renderCandidates();
        return;
    }
    if (app.recordsCandidates?.node === node && app.recordsCandidates.rows.length) return;
    app.recordsCandidates = {node, rows: [], source: "pending"};
    renderCandidates();
    try {
        const data = await api("/record-analysis/" + encodeURIComponent(row.id) + "?node=" + node);
        if (app.recordsCandidates?.node !== node) return;
        app.recordsAnalysis[node] = {rows: data.candidates || [], source: "live",
            turn: data.turn, visits: data.visits};
        app.recordsCandidates = {node, ...app.recordsAnalysis[node]};
        renderCandidates();
    } catch (error) {
        if (app.recordsCandidates?.node !== node) return;
        app.recordsCandidates = {node, rows: [], source: "error", error: error.message};
        renderCandidates();
    }
}

function renderCandidates() {
    const box = $("records-candidates");
    const data = app.recordsCandidates;
    const rows = data?.rows || [];
    $("records-candidates-note").textContent = data?.source === "trial"
        ? "试下局面" + (data.visits ? " · " + data.visits + " visits" : "")
        : data?.source === "live" ? (data.visits ? data.visits + " visits" : "现场分析") : "";
    // 实战选点: 这一局面实际下出的下一手。review 里带排名与评级; 还没复盘时退到棋盘路径的坐标。
    const ply = data?.node;
    const reviewMove = (app.recordsDetail?.review?.moves || []).find(item => item.n === ply + 1);
    const pathMove = app.recordsView?.latest?.path?.[ply];
    const nextOnPath = pathMove && pathMove.n === ply + 1 ? pathMove : null;
    const actual = data?.source !== "trial" && (reviewMove?.coord || nextOnPath?.coord) ? {
        move: reviewMove?.coord || nextOnPath.coord,
        color: reviewMove?.color || nextOnPath?.color || (data?.turn === "w" ? "w" : "b"),
        grade: reviewMove?.grade || "",
        rank: reviewMove?.rank || null,
        rankNote: reviewMove?.source === "post" ? "（重排）" : "",
        prior: reviewMove?.prior ?? null,
        scoreLead: reviewMove?.score_lead ?? null,
        winrate: reviewMove?.winrate ?? null,
    } : null;
    let actualLine = null;
    if (actual) {
        actualLine = node("div", null, "actual-move");
        const meta = ["第 " + (ply + 1) + " 手"];
        if (actual.rank) meta.push("AI 第 " + actual.rank + " 位" + actual.rankNote);
        // review 里的目差与胜率是黑方口径, 实战行换算成落子方口径, 与候选列一致。
        if (actual.scoreLead != null) meta.push("领先 " + (actual.color === "w" ? -actual.scoreLead : actual.scoreLead).toFixed(1) + " 目");
        if (actual.winrate != null) meta.push("胜率 " + ((actual.color === "w" ? 1 - actual.winrate : actual.winrate) * 100).toFixed(1) + "%");
        actualLine.append(node("span", "实战选点", "actual-label"),
            node("i", null, "stone " + (actual.color === "w" ? "white" : "black")),
            node("strong", actual.move));
        if (actual.grade) {
            const gradeNames = {perfect: "Perfect", great: "Great", good: "Good", bad: "Bad"};
            const grade = node("span", gradeNames[actual.grade] || actual.grade, "actual-grade");
            grade.dataset.grade = actual.grade;
            actualLine.append(grade);
        }
        actualLine.append(node("span", meta.join(" · "), "actual-meta"));
        actualLine.title = "点击在棋盘上落下这一手";
        actualLine.onclick = () => recordsGo(ply + 1).catch(error => notice(error.message, true));
    }
    if (!rows.length) {
        const text = data?.source === "pending" ? "正在分析当前局面…"
            : data?.source === "error" ? data.error
            : "该局面没有候选数据，重新复盘后可生成。";
        box.replaceChildren(...(actualLine ? [actualLine, node("p", text, "empty")] : [node("p", text, "empty")]));
        renderVariation();
        return;
    }
    const head = node("div", null, "candidate-row head");
    head.append(node("span", "推荐选点"), node("span", "推荐度"),
        node("span", "领先(目)"), node("span", "胜率(%)"));
    const items = rows.map((row, index) => {
        const line = node("div", null, "candidate-row");
        if (index === 0) line.dataset.best = "true";
        const isActual = Boolean(actual && row.move && row.move.toLowerCase() === actual.move.toLowerCase());
        if (isActual) line.dataset.actual = "true";
        const move = node("span", null, "candidate-move");
        move.append(node("i", null, "stone " + (data.turn === "w" ? "white" : "black")), node("b", row.move));
        if (index === 0) move.append(node("em", "最佳", "candidate-tag"));
        if (isActual) move.append(node("em", "实战", "candidate-tag actual"));
        const priorCell = node("span", null, "candidate-prior");
        const priorFill = node("i", null, "candidate-bar-fill");
        priorFill.style.width = row.prior == null ? "0%" : Math.min(100, Math.max(0, row.prior * 100)) + "%";
        const priorBar = node("span", null, "candidate-bar");
        priorBar.append(priorFill);
        priorCell.append(node("span", row.prior == null ? "—" : Math.round(row.prior * 100) + "%"), priorBar);
        line.append(move, priorCell,
            node("span", row.score_lead == null ? "—" : row.score_lead.toFixed(1)),
            node("span", row.winrate == null ? "—" : (row.winrate * 100).toFixed(1)));
        line.onclick = () => {
            app.recordsPv = app.recordsPv?.move === row.move ? null : row;
            renderCandidates();
            renderRecordBoard();
        };
        if (app.recordsPv?.move === row.move) line.dataset.selected = "true";
        return line;
    });
    box.replaceChildren(...(actualLine ? [actualLine] : []), head, ...items);
    renderVariation();
}

function renderVariation() {
    const line = $("records-variation");
    const pv = app.recordsPv?.pv || [];
    line.hidden = !pv.length;
    line.textContent = pv.length ? "变化图：" + pv.join(" → ") : "";
}

// 局面解说是跟着局面走的共用组件: 每个界面挂一个实例, 只负责把自己的当前局面
// 交进来 (context), 生成/缓存/翻手失效逻辑与界面无关。结果按 context.key 缓存,
// 来回翻手不重复调模型; 翻走时在途结果只入缓存不渲染。
function createCommentaryPanel(ids, hooks) {
    const panel = {key: "", request: 0};
    function render(result) {
        const box = $(ids.result);
        if (!box) return;
        const note = ids.note ? $(ids.note) : null;
        if (note) note.textContent = result ? "第 " + result.state.move_number + " 手" : "";
        const button = ids.button ? $(ids.button) : null;
        if (button) button.title = hooks.title?.() || "";
        if (!result) {
            box.replaceChildren(node("p", hooks.emptyText(), "empty"));
            return;
        }
        const facts = node("ul", null, "facts");
        for (const fact of result.facts || []) facts.append(node("li", fact));
        const header = node("p", modelLabel(result.model_config?.model || app.overview?.model) + " · 第 " +
            result.state.move_number + " 手", "muted");
        box.replaceChildren(header, node("p", result.commentary), facts);
    }
    function sync() {
        const ctx = hooks.context();
        const key = ctx ? ctx.key : "";
        if (key !== panel.key) {
            panel.key = key;
            panel.request++;
            render(ctx ? ctx.cached() || null : null);
        }
        hooks.afterSync?.();
    }
    async function generate() {
        const ctx = hooks.context();
        if (!ctx || ctx.disabled) return;
        const cached = ctx.cached();
        if (cached) {
            render(cached);
            return;
        }
        const key = ctx.key;
        const request = ++panel.request;
        const result = await ctx.generate();
        ctx.store(result);
        if (request !== panel.request || hooks.context()?.key !== key) return;
        render(result);
    }
    return {sync, generate, reset: () => { panel.key = ""; panel.request++; }};
}

function recordsCommentKey() {
    const row = app.recordsDetail;
    const state = app.recordsView?.state;
    if (!row || !state) return "";
    const config = app.overview?.model_config || {};
    return [row.id, state.move_number, $("records-comment-engine")?.checked ? "engine" : "plain",
        config.model || "", config.effort || "", app.recordsTrialMode ? "trial" : ""].join(":");
}

const recordsCommentPanel = createCommentaryPanel(
    {result: "records-comment-result", note: "records-comment-note", button: "records-comment-generate"},
    {
        context() {
            const row = app.recordsDetail;
            const state = app.recordsView?.state;
            if (!row || !state) return null;
            const key = recordsCommentKey();
            return {
                key, disabled: Boolean(app.recordsTrialMode),
                cached: () => app.recordsComments[key] || null,
                store: result => { app.recordsComments[key] = result; },
                generate: () => api("/records/comment", {id: row.id,
                    node: state.current_node_id ?? state.move_number,
                    engine: $("records-comment-engine").checked}),
            };
        },
        emptyText: () => app.recordsTrialMode
            ? "试下模式：退出试下后可对当前棋谱局面生成解说。"
            : "跳到任意一手后生成解说。",
        title: () => app.recordsTrialMode ? "试下模式下不可解说，退出试下后生成" : "",
        afterSync: () => syncButtons(),
    });

const matchCommentPanel = createCommentaryPanel(
    {result: "match-comment-result", note: "match-comment-note", button: "match-comment-generate"},
    {
        context() {
            const match = app.match;
            const state = match?.state;
            if (!match || !state) return null;
            const config = app.overview?.model_config || {};
            const key = [match.id, state.move_number, state.version,
                $("match-comment-engine")?.checked ? "engine" : "plain",
                config.model || "", config.effort || ""].join(":");
            return {
                key, disabled: false,
                cached: () => app.matchComments[key] || null,
                store: result => { app.matchComments[key] = result; },
                generate: () => api("/comment", {id: match.id,
                    node: state.current_node_id ?? "end",
                    engine: $("match-comment-engine").checked}),
            };
        },
        emptyText: () => "对当前局面生成解说；对局继续落子后请重新生成。",
        afterSync: () => syncButtons(),
    });

function renderRecordBoard() {
    const view = app.recordsView;
    const state = view?.state;
    const latest = view?.latest;
    // 最新一手只由棋盘中心的红色小点标记，不再叠加评级大环。
    const markers = [];
    // 选中的候选着法: 把变化图按 1、2、3… 叠在棋盘上。
    const pv = app.recordsPv?.pv || [];
    pv.forEach((coord, index) => {
        if (coord && coord.toLowerCase() !== "pass") markers.push({coord, label: index + 1});
    });
    const trial = app.recordsTrialMode && app.recordsTrial ? app.recordsTrial : null;
    const posKey = recordsPosKey();
    if (app.recordsOwnership && app.recordsOwnKey !== posKey) {
        app.recordsOwnership = null;
        app.recordsOwnNote = "";
    }
    const ownership = app.recordsOwnership && app.recordsOwnKey === posKey ? app.recordsOwnership : null;
    recordsBoard.render(trial?.state || state, {markers, playable: Boolean(trial), ownership});
    $("records-board-size").textContent = (state?.size || 19) + " × " + (state?.size || 19);
    $("records-board-meta").textContent = state
        ? "第 " + state.move_number + " / " + (latest?.move_number || 0) + " 手" +
          (state.game_info?.RE ? " · " + resultName(state.game_info.RE) : "")
        : "用下方进度条或走势图跳到任意一手。";
    const total = latest?.move_number || 0;
    const ply = state?.move_number || 0;
    $("records-ply").textContent = state ? "第 " + ply + "/" + total + " 手" : "第 0/0 手";
    const scrub = $("records-scrub");
    scrub.max = String(total);
    scrub.value = String(ply);
    scrub.disabled = !total;
    $("records-first").disabled = !ply;
    $("records-back10").disabled = !ply;
    $("records-prev").disabled = !ply;
    $("records-next").disabled = ply >= total;
    $("records-fwd10").disabled = ply >= total;
    $("records-end").disabled = ply >= total;
    if (trial) {
        $("records-board-meta").textContent = trial.moves.length
            ? "试下中（从第 " + trial.ply + " 手起）：" + trial.moves.join(" → ")
            : "试下模式：点击棋盘空点落子";
        $("records-ply").textContent = "第 " + ply + "/" + total + " 手 · 试下 " + trial.moves.length + " 手";
    }
    if (state && !trial && app.recordsCandidates?.node !== state.move_number) {
        app.recordsPv = null;
        loadRecordCandidates(state.move_number).catch(error => notice(error.message, true));
    }
    syncRecordsTools();
    recordsCommentPanel.sync();
}

function recordsPosKey() {
    const id = app.recordsDetail?.id || "";
    if (app.recordsTrialMode && app.recordsTrial) {
        return id + ":" + app.recordsTrial.ply + "+" + app.recordsTrial.moves.join(",");
    }
    return id + ":" + (app.recordsView?.state?.move_number || 0);
}

function syncRecordsTools() {
    const toggle = $("records-trial-toggle");
    if (!toggle) return;
    toggle.setAttribute("aria-pressed", String(app.recordsTrialMode));
    toggle.textContent = app.recordsTrialMode ? "退出试下" : "试下";
    toggle.disabled = app.recordsTrialBusy;
    const moves = app.recordsTrial?.moves || [];
    const undo = $("records-trial-undo");
    undo.hidden = !(app.recordsTrialMode && moves.length);
    undo.disabled = app.recordsTrialBusy;
    const own = $("records-ownership-toggle");
    own.setAttribute("aria-pressed", String(Boolean(app.recordsOwnership && app.recordsOwnKey === recordsPosKey())));
    own.disabled = app.recordsTrialBusy;
    const note = $("records-trial-note");
    note.hidden = !(app.recordsTrialMode && moves.length);
    if (!note.hidden) note.textContent = "已试下 " + moves.length + " 手";
    const ownNote = $("records-own-note");
    ownNote.hidden = !app.recordsOwnNote;
    ownNote.textContent = app.recordsOwnNote;
}

function clearRecordsOwnership() {
    app.recordsOwnership = null;
    app.recordsOwnKey = "";
    app.recordsOwnNote = "";
}

function exitTrial() {
    if (!app.recordsTrialMode && !app.recordsTrial) return;
    app.recordsTrialMode = false;
    app.recordsTrial = null;
    app.recordsPv = null;
    clearRecordsOwnership();
    if (app.recordsCandidates?.source === "trial") app.recordsCandidates = null;
    syncRecordsTools();
}

async function refreshTrial(moves) {
    const row = app.recordsDetail;
    if (!row) return;
    const ply = app.recordsTrial?.ply ?? recordsPly();
    app.recordsTrialBusy = true;
    syncRecordsTools();
    try {
        const data = await api("/records/trial", {id: row.id, node: ply, moves, visits: 100});
        if (!app.recordsTrialMode || app.recordsDetail?.id !== row.id || recordsPly() !== ply) return;
        app.recordsTrial = {ply, moves: data.moves || moves, state: data.state};
        app.recordsCandidates = {node: ply, rows: data.candidates || [], source: "trial",
            turn: data.turn, visits: data.visits};
        app.recordsPv = null;
        clearRecordsOwnership();
        renderCandidates();
        renderRecordBoard();
    } finally {
        app.recordsTrialBusy = false;
        syncRecordsTools();
    }
}

function trialMove(coord) {
    if (!app.recordsTrialMode || app.recordsTrialBusy || !app.recordsDetail) return;
    const moves = [...(app.recordsTrial?.moves || []), coord];
    refreshTrial(moves).catch(error => notice(error.message, true));
}

function toggleRecordsTrial() {
    if (app.recordsTrialMode) {
        exitTrial();
        renderRecordBoard();
        return;
    }
    if (!app.recordsDetail || !app.recordsView?.state) return;
    app.recordsTrialMode = true;
    app.recordsTrial = {ply: recordsPly(), moves: [], state: app.recordsView.state};
    app.recordsPv = null;
    renderRecordBoard();
}

async function undoRecordsTrial() {
    if (!app.recordsTrialMode || app.recordsTrialBusy || !app.recordsTrial?.moves.length) return;
    const moves = app.recordsTrial.moves.slice(0, -1);
    if (!moves.length) {
        app.recordsTrial = {ply: app.recordsTrial.ply, moves: [], state: app.recordsView.state};
        app.recordsCandidates = null;
        app.recordsPv = null;
        clearRecordsOwnership();
        renderRecordBoard();
        return;
    }
    await refreshTrial(moves);
}

async function toggleRecordsOwnership() {
    const row = app.recordsDetail;
    if (!row || app.recordsTrialBusy) return;
    const key = recordsPosKey();
    if (app.recordsOwnership && app.recordsOwnKey === key) {
        clearRecordsOwnership();
        renderRecordBoard();
        return;
    }
    const inTrial = Boolean(app.recordsTrialMode && app.recordsTrial);
    const basePly = inTrial ? app.recordsTrial.ply : recordsPly();
    const trialMoves = inTrial ? app.recordsTrial.moves : [];
    app.recordsTrialBusy = true;
    syncRecordsTools();
    try {
        const data = await api("/records/trial", {id: row.id, node: basePly, moves: trialMoves,
            ownership: true, visits: 100});
        if (app.recordsDetail?.id !== row.id || recordsPosKey() !== key) return;
        if (!data.ownership) throw new Error("KataGo 没有返回形势图");
        app.recordsOwnership = data.ownership;
        app.recordsOwnKey = key;
        const lead = data.root?.score_lead;
        const winrate = data.root?.winrate;
        app.recordsOwnNote = "形势判断：" + (typeof lead === "number" ?
            (lead >= 0 ? "黑方领先约 " : "白方领先约 ") + Math.abs(lead).toFixed(1) + " 目" : "已叠加形势图") +
            (typeof winrate === "number" ? "（黑胜率 " + (winrate * 100).toFixed(1) + "%）" : "");
        if (inTrial && app.recordsTrial) {
            app.recordsTrial = {ply: basePly, moves: data.moves || trialMoves, state: data.state};
            app.recordsCandidates = {node: basePly, rows: data.candidates || [], source: "trial",
                turn: data.turn, visits: data.visits};
            renderCandidates();
        }
        renderRecordBoard();
    } finally {
        app.recordsTrialBusy = false;
        syncRecordsTools();
    }
}

async function recordsGo(n) {
    exitTrial();
    const view = app.recordsView;
    const row = app.recordsDetail;
    if (!view?.latest || !row) return;
    const latest = view.latest.move_number;
    const node = n <= 0 ? view.latest.root_node_id : n >= latest ? "end" : view.latest.path[n - 1].id;
    const request = ++view.request;
    const state = await api("/record-position/" + encodeURIComponent(row.id) +
        "?node=" + encodeURIComponent(node));
    if (request !== view.request) return;
    view.state = state;
    if (node === "end") view.latest = state;
    renderRecordBoard();
}

function inlineNodes(text) {
    const out = [];
    const pattern = /\*\*(.+?)\*\*|`([^`]+)`|\*([^*\n]+)\*/g;
    let last = 0;
    let match;
    while ((match = pattern.exec(text))) {
        if (match.index > last) out.push(text.slice(last, match.index));
        out.push(node(match[1] !== undefined ? "strong" : match[2] !== undefined ? "code" : "em",
            match[1] ?? match[2] ?? match[3]));
        last = pattern.lastIndex;
    }
    if (last < text.length) out.push(text.slice(last));
    return out;
}

function markdownNodes(text) {
    const lines = String(text || "").replace(/\r\n?/g, "\n").split("\n");
    const separator = row => /^\s*\|?[\s:|-]*-[\s:|-]*\|?\s*$/.test(row) && row.includes("|");
    const cells = row => row.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map(cell => cell.trim());
    const bullet = row => /^\s*[-*+]\s+(.*)$/.exec(row);
    const ordered = row => /^\s*\d+[.)]\s+(.*)$/.exec(row);
    const heading = row => /^(#{1,4})\s+(.+?)\s*$/.exec(row);
    const quote = row => /^\s*>\s?(.*)$/.exec(row);
    const rule = row => /^\s*(-{3,}|\*{3,})\s*$/.test(row);
    const table = (row, next) => /^\s*\|/.test(row) && separator(next || "");
    const startsBlock = (row, next) => Boolean(heading(row) || bullet(row) || ordered(row) || quote(row)) ||
        rule(row) || table(row, next);
    const out = [];
    for (let i = 0; i < lines.length;) {
        const line = lines[i];
        if (!line.trim()) { i++; continue; }
        const head = heading(line);
        if (head) {
            const element = node("h" + Math.min(head[1].length + 1, 5));
            element.append(...inlineNodes(head[2]));
            out.push(element);
            i++;
            continue;
        }
        if (rule(line)) { out.push(node("hr")); i++; continue; }
        if (table(line, lines[i + 1])) {
            const headRow = node("tr");
            for (const cell of cells(line)) {
                const th = node("th");
                th.append(...inlineNodes(cell));
                headRow.append(th);
            }
            const body = node("tbody");
            for (i += 2; i < lines.length && /^\s*\|/.test(lines[i]); i++) {
                const row = node("tr");
                for (const cell of cells(lines[i])) {
                    const td = node("td");
                    td.append(...inlineNodes(cell));
                    row.append(td);
                }
                body.append(row);
            }
            const head = node("thead");
            head.append(headRow);
            const grid = node("table", null, "coach-table");
            grid.append(head, body);
            out.push(grid);
            continue;
        }
        const itemPattern = bullet(line) ? bullet : ordered;
        if (bullet(line) || ordered(line)) {
            const list = node(bullet(line) ? "ul" : "ol");
            for (; i < lines.length; i++) {
                const match = itemPattern(lines[i]);
                if (!match) break;
                const item = node("li");
                item.append(...inlineNodes(match[1]));
                list.append(item);
            }
            out.push(list);
            continue;
        }
        if (quote(line)) {
            const block = node("blockquote");
            const parts = [];
            for (; i < lines.length; i++) {
                const match = quote(lines[i]);
                if (!match) break;
                if (parts.length) parts.push(node("br"));
                parts.push(...inlineNodes(match[1]));
            }
            block.append(...parts);
            out.push(block);
            continue;
        }
        const paragraph = node("p");
        const parts = [];
        for (; i < lines.length && lines[i].trim() && !startsBlock(lines[i], lines[i + 1]); i++) {
            if (parts.length) parts.push(node("br"));
            parts.push(...inlineNodes(lines[i].trim()));
        }
        paragraph.append(...parts);
        out.push(paragraph);
    }
    return out;
}

function renderCoachTitle() {
    // 详情显示会话标题 (手动名优先, 否则首句派生); 列表/历史/新建用固定标题。
    const panel = typeof coachPanel !== "undefined" ? coachPanel : null;
    const mode = app.coach.mode || "list";
    const title = $("coach-title");
    const meta = $("coach-meta");
    const detail = mode === "detail" && panel?.thread;
    const name = detail ? panel.thread.display_title || panel.thread.title || "围棋讨论"
        : ({new: "新会话", history: "全部会话", legacy: "旧版记录"})[mode] || "最近会话";
    title.textContent = name;
    title.title = name;
    meta.hidden = !detail || panel.thread.status !== "archived";
    meta.textContent = meta.hidden ? "" : "已归档，恢复后可继续讨论。";
}

function wsFormatTime(stamp) {
    if (!stamp) return "";
    const date = new Date(String(stamp).replace(" ", "T"));
    if (!Number.isFinite(date.getTime())) return "";
    const now = new Date();
    const minutes = Math.floor((now - date) / 60000);
    if (minutes < 1) return "刚刚";
    if (minutes < 60) return minutes + " 分钟前";
    if (date.toDateString() === now.toDateString()) return Math.floor(minutes / 60) + " 小时前";
    now.setDate(now.getDate() - 1);
    if (date.toDateString() === now.toDateString()) return "昨天";
    return date.toLocaleDateString("zh-CN", {month: "short", day: "numeric"});
}

const WS_TASK_STATUS_LABELS = {
    queued: "已排队", running: "进行中", waiting_task: "等待子任务",
    waiting_user: "等补充", partial: "已中断，可继续", needs_review: "待处理",
    failed: "未完成", succeeded: "已完成", cancelled: "已取消"
};

function wsTaskStatusName(status) {
    return WS_TASK_STATUS_LABELS[status] || status || "";
}

function wsTaskStatusText(row) {
    if (!row) return "";
    // 本函数保持自包含, 便于按源码切片单独测试 (ai.js 是整页脚本)。
    const labels = {queued: "已排队", running: "进行中", waiting_task: "等待子任务",
        waiting_user: "等补充", partial: "已中断，可继续", needs_review: "待处理",
        failed: "未完成"};
    const status = row.task_status || "";
    // partial/needs_review 的任务已经停下, 即使不在 active_tasks 里也要让用户看见
    // 可继续/待处理; failed 同样常驻。其余状态只在任务仍活跃时显示。
    if (status === "partial" || status === "needs_review" || status === "failed") {
        return labels[status];
    }
    if (!row.has_active_task) return "";
    return labels[status] || "进行中";
}

/* 工作区任务入口: 任务属于另一条会话时先切过去再跟随, 否则只在当前会话上方
 * 打开任务卡; 不新建导航体系, 仍走 #coach/thread/{id} 与 coachOpenThread。 */
async function wsOpenTask(task, message) {
    if (!task || typeof coachPanel === "undefined") return "";
    const threadId = task.thread_id || "";
    const current = coachPanel.thread?.thread_id || coachPanel.sessionKey || "";
    if (threadId && threadId !== current) {
        if (typeof coachOpenThread === "function") await coachOpenThread(threadId);
        location.hash = "#coach/thread/" + encodeURIComponent(threadId);
    }
    coachPanel.taskId = task.task_id;
    coachWatchTask();
    coachRefreshTaskCard().catch(error => notice(error.message, true));
    notice(message || "已在上方任务卡跟随这个任务。");
    return threadId;
}

function renderWsSessionRows(container, rows, open) {
    if (!container) return;
    container.replaceChildren();
    if (!rows.length) {
        if (container.id === "ws-history-list") {
            container.append(node("p", app.coach.history.search ? "没有匹配的会话，试试别的关键词。" : "这里还没有会话。", "empty"));
        }
        return;
    }
    for (const row of rows) {
        const btn = node("button", null, "ws-session-row");
        btn.type = "button";
        const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
        const use = document.createElementNS(icon.namespaceURI, "use");
        use.setAttribute("href", "#icon-chat");
        icon.append(use);
        btn.append(icon);
        if (row.unread) {
            const dot = node("span", "", "ws-unread-dot");
            dot.setAttribute("aria-label", "未读");
            btn.append(dot);
        }
        const label = node("span", row.title || "未命名会话", "ws-session-title");
        label.title = row.title || "";
        btn.append(label);
        const statusText = wsTaskStatusText(row);
        if (statusText) btn.append(node("span", statusText, "ws-session-status"));
        if ((row.status || "active") === "archived") {
            btn.append(node("span", "已归档", "ws-session-status"));
        }
        const stamp = node("time", wsFormatTime(row.activity_at), "ws-session-time");
        stamp.title = row.activity_at || "";
        if (container.id === "ws-history-list" && row.message_count) {
            btn.append(node("span", row.message_count + " 条消息", "ws-message-count"));
        }
        btn.append(stamp);
        btn.onclick = () => open(row);
        container.append(btn);
    }
}

function wsSummariesUrl(params) {
    const query = new URLSearchParams({scope: "general"});
    for (const [key, value] of Object.entries(params || {})) {
        if (value) query.set(key, value);
    }
    return "/coach/threads?" + query.toString();
}

async function refreshWsRecent() {
    const packet = await api(wsSummariesUrl({limit: 3, status: "active"}));
    if (!Number.isInteger(packet.total)) {
        // 早期服务忽略 scope, 会返回包括内部备课任务在内的全部线程。
        $("ws-sessions").replaceChildren(node("p", "会话服务需要更新，请重启工作台服务。", "empty"));
        $("ws-list").querySelector(".ws-all").hidden = true;
        return;
    }
    app.coach.recent = packet.threads || [];
    app.coach.recentTotal = packet.total || 0;
    renderWsSessionRows($("ws-sessions"), app.coach.recent, row => {
        app.coach.returnHash = "";
        location.hash = "#coach/thread/" + encodeURIComponent(row.thread_id);
    });
    $("ws-count").textContent = app.coach.recentTotal
        ? "（" + app.coach.recentTotal + "）" : "";
    syncWsWelcome();
    // 模型首轮后命名完成: 同步当前详情页标题 (轮询不抢焦点)。
    const panel = typeof coachPanel !== "undefined" ? coachPanel : null;
    const current = app.coach.recent.find(row => row.thread_id === panel?.thread?.thread_id);
    // 后端标题仍是通用默认（模型命名未回写）时不覆盖前端按首句派生的标题,
    // 免得刚发完消息标题又变回「新会话」。
    const genericTitle = title => !title || title === "综合学习" || title === "新会话";
    if (current && panel.thread && !genericTitle(current.title)
            && (panel.thread.display_title || panel.thread.title) !== current.title) {
        panel.thread = {...panel.thread, title: current.title,
            display_title: current.title};
        if (app.coach.mode === "detail") renderCoachTitle();
    }
    return packet;
}

function syncWsWelcome() {
    const mode = app.coach.mode;
    const welcome = mode === "new" || (mode === "list" && !app.coach.recentTotal);
    $("ws-start").hidden = !welcome;
    $("ws-prompts").hidden = mode !== "list" && mode !== "new";
    $("ws-list").querySelector(".ws-all").hidden = !app.coach.recentTotal;
    $("ws-coach-thread").hidden = mode !== "detail" && mode !== "legacy";
}

async function refreshWsHistory(reset) {
    const state = app.coach.history;
    state.status = $("ws-history-filter")?.value || state.status || "active";
    state.search = $("ws-search")?.value || "";
    const seq = state.seq = (state.seq || 0) + 1;
    const params = {limit: 20, status: state.status, search: state.search};
    if (!reset && state.cursor) params.cursor = state.cursor;
    const packet = await api(wsSummariesUrl(params));
    if (state.seq !== seq) return;
    if (!Number.isInteger(packet.total)) {
        $("ws-history-list").replaceChildren(node("p", "请重启工作台服务以使用会话历史。", "empty"));
        return;
    }
    if (reset) {
        state.rows = packet.threads || [];
        state.cursor = packet.next_cursor || "";
    } else {
        state.rows = [...state.rows, ...(packet.threads || [])];
        state.cursor = packet.next_cursor || "";
    }
    state.total = packet.total || 0;
    renderWsSessionRows($("ws-history-list"), state.rows, row => {
        const list = $("ws-history-list");
        app.coach.historyScroll = list ? list.scrollTop : 0;
        app.coach.returnHash = "#coach/history/all";
        location.hash = "#coach/thread/" + encodeURIComponent(row.thread_id);
    });
    $("ws-history-count").textContent = state.total ? state.total + " 条" : "";
    const more = $("ws-load-more");
    if (more) more.hidden = !state.cursor || state.rows.length >= state.total;
    return packet;
}

function renderWsMode(mode) {
    app.coach.mode = mode;
    const list = $("ws-list");
    const history = $("ws-history");
    const threadEl = $("ws-coach-thread");
    if (list) list.hidden = mode !== "list";
    if (history) history.hidden = mode !== "history";
    const showChat = mode === "detail" || mode === "legacy";
    if (threadEl) threadEl.hidden = !showChat;
    for (const id of ["ws-context-chips", "ws-task-card", "ws-earlier"]) {
        const el = $(id);
        if (el && id !== "ws-task-card") el.hidden = !showChat || (id === "ws-earlier" && !coachPanel.hasMore);
    }
    const card = $("ws-task-card");
    if (card && !showChat) card.hidden = true;
    const back = $("ws-back");
    if (back) back.hidden = mode === "list";
    const rename = $("ws-rename");
    const archive = $("ws-archive");
    const isDetail = mode === "detail";
    $("view-coach").dataset.mode = mode;
    $("ws-options").open = false;
    $("ws-options").hidden = !isDetail;
    $("ws-history-count").hidden = mode !== "history";
    $("ws-history-btn").hidden = mode === "history";
    $("coach-new").hidden = mode === "new";
    $("ws-coach-form").hidden = mode === "history" || (isDetail && coachPanel.thread?.status === "archived");
    $("ws-coach-question").placeholder = isDetail ? "继续提问或补充要求…" : "告诉教练你想学什么，或问一个围棋问题…";
    syncWsWelcome();
    if (rename) rename.hidden = !isDetail;
    if (archive) {
        archive.hidden = !isDetail;
        const panel = typeof coachPanel !== "undefined" ? coachPanel : null;
        const archived = (panel?.thread?.status || "active") === "archived";
        archive.textContent = archived ? "恢复" : "归档";
    }
    renderCoachTitle();
}

function wsCurrentAttachKey() {
    const panel = typeof coachPanel !== "undefined" ? coachPanel : null;
    return panel?.thread?.thread_id || panel?.sessionKey || "new";
}

function saveWsAttachState() {
    app.coach.attachByThread[wsCurrentAttachKey()] = {
        attach: {...app.coach.attach}, attachKey: app.coach.attachKey || ""};
}

function restoreWsAttachState(key) {
    const saved = app.coach.attachByThread[key || wsCurrentAttachKey()];
    app.coach.attach = saved ? {...saved.attach} : {};
    app.coach.attachKey = saved ? saved.attachKey : "";
    if (typeof coachPanel !== "undefined") {
        for (const key of ["course_id", "course_version", "question_id", "record_id",
                         "practice_session_id", "practice_state"]) {
            delete coachPanel.context[key];
        }
        Object.assign(coachPanel.context, app.coach.attach);
    }
    const select = $("ws-attach");
    if (select) select.value = app.coach.attachKey || "";
    syncWsReference();
}

function onCoachThreadCreated(thread, firstMessage) {
    // 首发建会话成功 (§6.4): 原地切换到详情路由 (replaceState 不重载页面),
    // 讨论对象状态从 "new" 迁到真实 Thread。
    const fromNew = app.coach.attachByThread.new;
    delete app.coach.attachByThread.new;
    if (fromNew) app.coach.attachByThread[thread.thread_id] = fromNew;
    if (!thread.display_title || thread.display_title === "综合学习") {
        thread.display_title = firstMessage.trim().slice(0, 40);
    }
    history.replaceState(null, "", "#coach/thread/" + encodeURIComponent(thread.thread_id));
    renderWsMode("detail");
    renderCoachTitle();
    const input = $("ws-coach-question");
    if (input) input.focus();
}

async function refreshSharedPlan(poll = false) {
    if (app.view !== "coach") return;
    const previous = app.coach.workspace;
    const state = poll ? JSON.stringify(await api("/coach/plans/state")) : null;
    if (poll && (app.coach.lastPlanState === state || previous !== app.coach.workspace)) return;
    const fresh = await api("/coach/workspace");
    if (app.view !== "coach" || previous !== app.coach.workspace) return;
    app.coach.lastPlanState = state;
    if (JSON.stringify(previous) !== JSON.stringify(fresh)) renderWorkspaceHome(fresh);
}

function startWsPoll() {
    if (app.coach.wsPoll) return;
    app.coach.wsPoll = setInterval(() => {
        if (app.view !== "coach" || document.hidden) return;
        if (!$("ws-home").contains(document.activeElement)) refreshSharedPlan(true).catch(() => {});
        if (["list", "detail"].includes(app.coach.mode) && !$("ws-sessions").contains(document.activeElement)) {
            refreshWsRecent().catch(() => {});
        }
        if (app.coach.mode === "history" && app.coach.history.rows.length <= 20
                && !$("ws-history-list").contains(document.activeElement)) {
            refreshWsHistory(true).catch(() => {});
        }
    }, 8000);
}

/* 旧文件会话的只读查看 (MC-13): 历史保留可读, 渲染进档案区自己的容器,
 * 不与工作区主对话共用 DOM, 不冒充已升级的执行状态。 */
function renderLegacyView() {
    const pane = $("coach-legacy-view");
    if (!pane) return;
    const session = app.coach.session;
    if (!session) {
        pane.hidden = true;
        pane.replaceChildren();
        return;
    }
    pane.hidden = false;
    const rows = [node("p", "旧会话「" + (session.title || "") + "」（只读存档）", "muted")];
    const summary = app.coach.context?.summary;
    if (summary) {
        const block = node("details", null, "coach-checkpoint");
        block.append(node("summary", "检查点摘要（压缩点之前的对话只保留这份摘要）"));
        const body = node("div", null, "coach-bubble");
        body.append(...markdownNodes(summary));
        block.append(body);
        rows.push(block);
    }
    for (const message of session.messages || []) {
        if (message.role === "user") {
            const row = node("div", null, "coach-turn user");
            row.append(node("p", message.content, "coach-bubble"));
            rows.push(row);
        } else if (message.role === "assistant" && (message.content || "").trim()) {
            const row = node("div", null, "coach-turn assistant");
            const bubble = node("div", null, "coach-bubble");
            bubble.append(...markdownNodes(message.content));
            row.append(bubble);
            rows.push(row);
        }
    }
    if (!rows.length) rows.push(node("p", "这个旧会话没有内容。", "empty"));
    pane.replaceChildren(...rows);
}

function renderCoachSessions() {
    const list = $("coach-sessions");
    const rows = app.coach.sessions || [];
    $("coach-session-count").textContent = rows.length ? rows.length + " 个" : "";
    list.replaceChildren(...rows.map(row => {
        const wrap = node("div", null, "session-row-wrap" +
            (row.id === app.coach.session?.id ? " active" : ""));
        const button = node("button", null, "session-row");
        button.type = "button";
        button.append(node("span", row.title, "session-title"),
            node("span", (row.turns || 0) + " 轮 · " + (row.updated || "").slice(5, 16), "session-meta"));
        button.onclick = () => busy(button, () => openCoachSession(row.id, false));
        const del = node("button", "删除", "button secondary compact danger");
        del.type = "button";
        del.onclick = () => busy(del, async () => {
            if (!del.dataset.armed) {
                del.dataset.armed = "1";
                del.textContent = "确认删除";
                setTimeout(() => { delete del.dataset.armed; del.textContent = "删除"; }, 4000);
                return;
            }
            await api("/coach/sessions/delete", {id: row.id});
            if (app.coach.session?.id === row.id) {
                app.coach.session = null;
                app.coach.context = null;
            }
            await refreshCoachSessions();
            renderCoach();
        });
        wrap.append(button, del);
        return wrap;
    }));
    if (!rows.length) list.append(node("p", "还没有旧会话。", "empty"));
}

function renderCoachProfile() {
    const stats = app.coach.stats;
    const pane = $("coach-record-metrics");
    if (!stats) {
        pane.replaceChildren();
        return;
    }
    const cards = [["复盘棋谱", (stats.analyzed || 0) + " / " + (stats.records || 0)],
        ["一选率", rateText(stats.top1_rate)],
        ["单手目差下降", dropText(stats.avg_score_drop)]];
    pane.replaceChildren(...cards.map(([label, value]) => {
        const card = node("div", null, "coach-metric");
        card.append(node("span", label), node("strong", value));
        return card;
    }));
}

function renderCoach() {
    renderCoachTitle();
    renderLegacyView();
    renderCoachSessions();
    renderMemories();
    syncButtons();
}

/* 长期记忆档案 (MC-22): 查看稳定条目, 可遗忘; 临时要求只影响本次对话不写这里。 */
async function renderMemories() {
    const box = $("coach-memories");
    if (!box) return;
    let rows = [];
    try {
        rows = (await api("/coach/memories")).memories || [];
    } catch (error) {
        box.replaceChildren(node("p", "记忆读取失败: " + error.message, "empty"));
        return;
    }
    $("memories-count").textContent = rows.length ? rows.length + " 条" : "";
    if (!rows.length) {
        box.replaceChildren(node("p", "还没有长期记忆。明确说“以后默认每天X分钟”或在下方保存。", "empty"));
        return;
    }
    box.replaceChildren(...rows.map(row => {
        const line = node("div", null, "ws-task-line");
        const value = row.value && typeof row.value === "object"
            ? Object.entries(row.value).map(([k, v]) => k + ": " + v).join(", ")
            : String(row.value ?? "");
        line.append(node("span", row.key + " · " + value + "（来源: " +
            (row.source || "user") + "）", "muted"));
        const forget = node("button", "遗忘", "button secondary compact danger");
        forget.type = "button";
        forget.onclick = () => busy(forget, async () => {
            await api("/coach/memories/forget", {key: row.key});
            notice("已遗忘这条记忆, 之后不会再自动恢复。");
            renderMemories();
        });
        line.append(forget);
        return line;
    }));
}

async function refreshCoachSessions() {
    const data = await api("/coach/sessions");
    app.coach.sessions = data.sessions;
}

async function fetchCoachSession(id, request) {
    const data = await api("/coach/session?id=" + encodeURIComponent(id));
    if (request !== app.coach.request) return;
    app.coach.session = data.session;
    app.coach.context = data.context;
    renderCoach();
}

async function openCoachSession(id, navigate = true) {
    if (navigate) {
        const hash = "#coach/" + encodeURIComponent(id);
        if (location.hash !== hash) {
            location.hash = hash;
            return;
        }
    }
    const request = ++app.coach.request;
    await fetchCoachSession(id, request);
}

/* 工作区首页 (MC1 §2.1): 按真实状态给下一步 —— 未完成课程、进行中任务、
 * 有证据时的一条建议、零数据时的开始入口。不编造水平画像。 */
function renderWorkspaceHome(packet) {
    const box = $("ws-home");
    if (!box) return;
    if (packet && packet === app.coach.workspace) return;
    const data = packet || {continue: [], active_tasks: [], recent_courses: [],
        counts: {records: 0, attempts: 0}};
    app.coach.workspace = data;
    const rows = [];
    const refreshHome = async () => {
        const fresh = await api("/coach/workspace").catch(() => null);
        if (fresh) renderWorkspaceHome(fresh);
    };
    const goal = data.goal || null;
    if (goal) {
        const card = node("div", null, "ws-card");
        card.append(node("p", "当前目标", "ws-card-title"),
            node("p", goal.text || "", "muted"));
        const actions = node("div", null, "actions");
        const match = (data.continue || []).find(c => c.enrollment_id === goal.enrollment_id);
        if (goal.enrollment_id) {
            const go = node("button", "继续目标课程", "button primary compact");
            go.type = "button";
            go.onclick = () => {
                location.hash = "#learn/" + encodeURIComponent(goal.enrollment_id) + "/" +
                    encodeURIComponent(match?.slide_id || "slide-01");
            };
            actions.append(go);
        }
        const done = node("button", "标记完成", "button secondary compact");
        done.type = "button";
        done.onclick = () => busy(done, async () => {
            await api("/coach/goals/" + encodeURIComponent(goal.goal_id) + "/complete", {});
            await refreshHome();
        });
        actions.append(done);
        card.append(actions);
        rows.push(card);
    }
    const plan = data.plan || null;
    const candidates = data.plan_candidates || [];
    const pending = [];
    const waiting = candidates.filter(item => item.change && !item.change.applied && !item.change.stale);
    const showSource = (parent, change) => {
        if (!change.thread_id) return;
        const source = node("a", "查看来源会话", "ws-change-source");
        source.href = "#coach/thread/" + encodeURIComponent(change.thread_id);
        parent.append(source);
    };
    const previousDays = new Map(Array.from(box.querySelectorAll(".ws-day"), el => [el.dataset.date, el.open]));
    const steps = plan?.steps || [];
    const progressFor = step => {
        const p = step.progress || {};
        const total = p.total_slides || p.total || 0;
        const count = p.done_slides || p.answered || 0;
        return {done: total > 0 && count >= total,
            text: total ? count + "/" + total + (p.total_slides ? " 页" : " 题") : ""};
    };
    const done = steps.filter(step => progressFor(step).done).length;
    $("ws-progress").textContent = steps.length ? done + " / " + steps.length + " 步完成" : "";
    if (waiting.length) $("ws-progress").textContent += " · " + waiting.length + " 条待确认";
    const settings = node("details", null, "ws-plan-settings");
    settings.append(node("summary", candidates.length ? "查看与切换方案" : "方案设置"));
    if (plan) {
        const card = node("div", null, "ws-schedule");
        const bar = node("progress");
        bar.max = steps.length || 1;
        bar.value = done;
        bar.setAttribute("aria-label", "学习方案完成进度");
        const tools = node("div", null, "ws-plan-tools");
        const adjust = node("button", "请教练调整", "button secondary compact");
        adjust.type = "button";
        adjust.onclick = async () => {
            if (["list", "history"].includes(app.coach.mode) || coachPanel.thread?.status === "archived") {
                await newCoachTopic();
            }
            const input = $("ws-coach-question");
            if (!input.value.trim()) {
                input.value = "请结合最近的学习表现，判断是否需要调整当前学习方案。若有必要，请调整尚未开始的步骤并说明原因。";
                input.dispatchEvent(new Event("input", {bubbles: true}));
            }
            input.focus();
        };
        tools.append(node("span", "各会话共享 · " +
            (plan.update_mode === "auto" ? "自动调整" : "更新由我确认"), "muted"), adjust);
        if (steps.length) card.append(bar);
        card.append(tools);
        if (plan.change?.applied && plan.change.base_id) {
            const last = node("details", null, "ws-last-change");
            last.append(node("summary", "上次调整了 " + plan.change.changed_steps.length + " 步"),
                node("p", plan.change.reason));
            for (const step of steps.filter(s => plan.change.changed_steps.includes(s.step_id))) {
                last.append(node("p", [step.date, step.purpose, step.minutes + " 分钟"].join(" · ")));
            }
            showSource(last, plan.change);
            card.append(last);
        }
        const head = node("div", null, "ws-task-line");
        settings.append(node("p", plan.title || "当前方案", "muted"));
        head.append(node("span", "更新方式"));
        const mode = document.createElement("select");
        mode.setAttribute("aria-label", "方案更新方式");
        for (const [value, text] of [["confirm", "更新由我确认"], ["auto", "自动调整"]]) {
            mode.append(option(value, text));
        }
        mode.value = plan.update_mode || "confirm";
        mode.onchange = () => busy(mode, async () => {
            await api("/coach/plans/" + encodeURIComponent(plan.plan_id) + "/settings",
                {update_mode: mode.value});
            notice(mode.value === "auto" ? "已开启自动调整未开始的步骤。" : "后续调整会先请你确认。");
            await refreshHome();
        });
        head.append(mode);
        settings.append(head);
        const today = new Date().toLocaleDateString("sv-SE");
        const groups = new Map();
        const activeDate = steps.find(step => step.date === today)?.date ||
            (steps.find(step => !progressFor(step).done) || steps[0])?.date;
        for (const step of steps) {
            if (!groups.has(step.date)) {
                const group = node("details", null, "ws-day");
                const date = step.date ? step.date.slice(5).replace("-", " 月 ") + " 日" : "待安排";
                const title = node("summary", (step.date === today ? "今天 · " : "") + date);
                const daily = steps.filter(item => item.date === step.date);
                title.append(node("span", daily.length + " 步", "muted"));
                group.append(title);
                group.dataset.date = step.date;
                group.open = previousDays.get(step.date) ?? (step.date === activeDate);
                groups.set(step.date, group);
                card.append(group);
            }
            const progress = progressFor(step);
            const line = node("div", null, "ws-task-line ws-step" + (progress.done ? " is-done" : ""));
            const body = node("div", null, "ws-step-body");
            const link = step.link;
            const [title, ...rest] = (step.purpose || step.completion || "学习任务").split(/[：:]/);
            const text = [step.minutes ? step.minutes + " 分钟" : "", progress.text].filter(Boolean);
            body.append(node("strong", title), node("span", text.join(" · "), "muted"));
            line.append(body);
            if (link?.type === "course" && link.mode === "continue") {
                const btn = node("button", "继续学习", "button primary compact");
                btn.type = "button";
                btn.onclick = () => {
                    location.hash = "#learn/" + encodeURIComponent(link.enrollment_id) + "/" +
                        encodeURIComponent(link.slide_id || "slide-01");
                };
                line.append(btn);
            } else if (link?.type === "course") {
                const btn = node("button", "开始学习", "button primary compact");
                btn.type = "button";
                btn.onclick = async () => {
                    try {
                        const packet = await api("/enrollments", {
                            course_id: link.course_id, course_version: link.version,
                            ...(link.demo ? {allow_demo: true} : {})});
                        const slideId = packet.activity?.payload?.slide_id || "slide-01";
                        location.hash = "#learn/" +
                            encodeURIComponent(packet.enrollment.enrollment_id) + "/" +
                            encodeURIComponent(slideId);
                    } catch (error) {
                        location.hash = "#courses/" + encodeURIComponent(link.course_id);
                    }
                };
                line.append(btn);
            } else if (link?.type === "assignment") {
                const btn = node("button", "打开题单", "button primary compact");
                btn.type = "button";
                btn.onclick = () => {
                    location.hash = "#practice/assignments/" + encodeURIComponent(link.assignment_id);
                };
                line.append(btn);
            } else if (link?.type === "generation" && link.course_id) {
                const btn = node("button", "开始学习", "button primary compact");
                btn.type = "button";
                btn.onclick = async () => {
                    try {
                        const packet = await api("/enrollments", {
                            course_id: link.course_id, course_version: link.version});
                        const slideId = packet.activity?.payload?.slide_id || "slide-01";
                        location.hash = "#learn/" +
                            encodeURIComponent(packet.enrollment.enrollment_id) + "/" +
                            encodeURIComponent(slideId);
                    } catch (error) {
                        location.hash = "#courses/" + encodeURIComponent(link.course_id);
                    }
                };
                line.append(btn);
            } else if (link?.type === "generation") {
                const btn = node("button", "查看备课" +
                    (link.task_status ? " · " + wsTaskStatusName(link.task_status) : ""),
                    "button secondary compact");
                btn.type = "button";
                btn.onclick = () => wsOpenTask(
                    {task_id: link.task_id, thread_id: link.thread_id},
                    "已在上方任务卡跟随备课任务。")
                    .catch(error => notice(error.message, true));
                line.append(btn);
            } else if (link?.type === "record") {
                const btn = node("button", "打开棋谱", "button secondary compact");
                btn.type = "button";
                btn.onclick = () => {
                    location.hash = "#records/" + encodeURIComponent(link.record_id);
                };
                line.append(btn);
            } else if (link?.type === "practice") {
                const btn = node("button", "打开习题练习", "button secondary compact");
                btn.type = "button";
                if (step.link_reason) btn.title = step.link_reason;
                btn.onclick = () => { location.hash = "#practice"; };
                line.append(btn);
            } else if (step.link_reason) {
                line.append(node("span", step.link_reason, "muted"));
            }
            const button = line.querySelector("button");
            if (button && progress.done) {
                button.classList.replace("primary", "secondary");
                button.textContent = link.type === "assignment" ? "查看题单" : "复习课程";
            }
            const day = groups.get(step.date);
            day.append(line);
            const extra = [rest.join("："), step.purpose && step.completion].filter(Boolean);
            if (extra.length) {
                const info = node("details", null, "ws-step-info");
                info.append(node("summary", title), node("p", extra.join(" · ")));
                body.firstChild.replaceWith(info);
            }
        }
        rows.unshift(card);
    }
    for (const item of candidates) {
        const proposal = node("div", null, "ws-proposal");
        const change = item.change;
        const suggested = change && !change.applied;
        const actions = node("div", null, "actions");
        const act = (label, action, primary) => {
            const button = node("button", label, "button compact " + (primary ? "primary" : "secondary"));
            button.type = "button";
            button.onclick = () => busy(button, async () => {
                try {
                    await api("/coach/plans/" + encodeURIComponent(item.plan_id) + "/" + action, {});
                    notice(action === "activate" ? "当前学习已更新，各会话共享。" : "已保留原安排。");
                } finally {
                    await refreshHome();
                }
            });
            actions.append(button);
        };
        if (suggested) {
            proposal.classList.add("ws-change");
            proposal.append(node("strong", change.stale ? "进度已变化，建议已过期" : "教练建议调整 · 待确认"),
                node("p", change.reason));
        } else proposal.append(node("strong", item.title || "备选方案"));
        for (const step of item.steps || []) {
            if (suggested && !change.changed_steps.includes(step.step_id)) continue;
            const old = suggested && steps.find(s => s.step_id === step.step_id);
            const describe = s => [s.date, s.purpose, s.minutes && s.minutes + " 分钟"].filter(Boolean).join(" · ");
            if (old) {
                const name = s => s.purpose.split(/[：:]/)[0];
                const diff = [];
                if (old.purpose !== step.purpose) diff.push(name(old) + " → " + name(step));
                if (old.date !== step.date) diff.push(old.date + " → " + step.date);
                if (old.minutes !== step.minutes) diff.push(old.minutes + " → " + step.minutes + " 分钟");
                if (!diff.length) diff.push(step.kind === "course" ? "替换课程" : "更换题单");
                proposal.append(node("p", (old.purpose === step.purpose ? name(step) + " · " : "") + diff.join(" · ")));
            } else proposal.append(node("p", (suggested ? "新增　" : "") + describe(step)));
        }
        if (!change?.stale) act(suggested ? "采用调整" : "采用方案", "activate", suggested);
        if (suggested) act(change.stale ? "清除建议" : "保留原安排", "dismiss", false);
        if (suggested) showSource(actions, change);
        proposal.append(actions);
        if (suggested && !change.stale) pending.push(proposal);
        else settings.append(proposal);
    }
    if (plan || candidates.length) rows.splice(plan ? 1 : 0, 0, settings);
    // 多个在学课程逐个列出 (MC-10 多候选时简洁选择), 第一个为主推荐;
    // 已被当前方案步骤直接链接的 Enrollment 不在下方重复出现。
    const planLinkedEnrollments = new Set(
        ((data.plan?.steps || []).map(s => s.link?.enrollment_id).filter(Boolean)));
    for (const cont of (data.continue || []).slice(0, 3)) {
        if (planLinkedEnrollments.has(cont.enrollment_id)) continue;
        const card = node("div", null, "ws-card");
        const total = cont.total_slides || 0;
        card.append(node("p", "继续学习", "ws-card-title"),
            node("p", "《" + cont.title + "》" + (cont.slide_number
                ? "第 " + cont.slide_number + " 页" : "") + (total
                ? " · 已学 " + (cont.done_slides || 0) + "/" + total + " 页" : ""), "muted"));
        const actions = node("div", null, "actions");
        // 无保存的离开位置: 只能从第一个未完成环节继续 (修订 §3.4); 全学完则为复习。
        const go = node("button", total && cont.done_slides >= total
            ? "复习这门课" : "从未完成处继续", "button primary compact");
        go.type = "button";
        go.onclick = () => {
            location.hash = "#learn/" + encodeURIComponent(cont.enrollment_id) + "/" +
                encodeURIComponent(cont.slide_id || "slide-01");
        };
        const resume = node("button", "接着上次问教练", "button secondary compact");
        resume.type = "button";
        resume.onclick = () => {
            // 带上次 Enrollment 引用再问: 冻结的上下文让教练知道接续哪门课哪一页附近。
            if (typeof coachPanel !== "undefined") {
                coachPanel.context = {...coachPanel.context,
                    enrollment_id: cont.enrollment_id,
                    course_id: cont.course_id,
                    course_version: cont.course_version};
            }
            wsAsk("接着上次教我");
        };
        actions.append(go, resume);
        if (!goal || goal.enrollment_id !== cont.enrollment_id) {
            const setGoal = node("button", "设为当前目标", "button secondary compact");
            setGoal.type = "button";
            setGoal.onclick = () => busy(setGoal, async () => {
                await api("/coach/goals", {
                    text: "学《" + cont.title + "》",
                    enrollment_id: cont.enrollment_id,
                    return_context: {slide_id: cont.slide_id || ""}});
                await refreshHome();
                notice("已把这门课设为当前目标。");
            });
            actions.append(setGoal);
        }
        card.append(actions);
        rows.push(card);
    }
    const cont = (data.continue || [])[0] || null;
    const tasks = data.active_tasks || [];
    if (tasks.length) {
        const card = node("div", null, "ws-card");
        card.classList.add("ws-active-tasks");
        card.append(node("p", "正在进行", "ws-card-title"));
        for (const task of tasks.slice(0, 3)) {
            const line = node("div", null, "ws-task-line");
            line.append(node("span", (task.goal || task.intent || "教练任务") +
                " · " + wsTaskStatusName(task.status), "muted"));
            const view = node("button", "查看", "button secondary compact");
            view.type = "button";
            view.onclick = () => wsOpenTask(task)
                .catch(error => notice(error.message, true));
            line.append(view);
            card.append(line);
        }
        rows.push(card);
    }
    const counts = data.counts || {records: 0, attempts: 0};
    const zeroData = !counts.records && !counts.attempts && !cont;
    if (zeroData) {
        const card = node("div", null, "ws-card");
        card.append(node("p", "从零开始也可以", "ws-card-title"),
            node("p", "还没有棋谱或答题记录, 不影响学习: 先学一个知识点, 或做几道题让教练了解你。", "muted"));
        const actions = node("div", null, "actions");
        const learn = node("button", "从零学一个知识点", "button primary compact");
        learn.type = "button";
        learn.onclick = () => wsAsk("我不会围棋, 先教我怎么吃子");
        const quiz = node("button", "做几题了解自己", "button secondary compact");
        quiz.type = "button";
        quiz.onclick = () => { location.hash = "#practice"; };
        actions.append(learn, quiz);
        card.append(actions);
        rows.push(card);
    } else if (counts.attempts || counts.records) {
        const card = node("div", null, "ws-card");
        const bits = [];
        if (counts.records) bits.push(counts.records + " 盘棋谱");
        if (counts.attempts) bits.push(counts.attempts + " 次习题作答");
        card.append(node("p", "已有学习记录", "ws-card-title"),
            node("p", "可依据 " + bits.join("与") + " 安排下一步; 样本细节在下方档案里。", "muted"));
        const actions = node("div", null, "actions");
        const next = node("button", "看看最近最需要练什么", "button primary compact");
        next.type = "button";
        next.onclick = () => wsAsk("看看最近错题, 今天教我最需要的");
        const record = node("button", "选一盘棋讲给我", "button secondary compact");
        record.type = "button";
        record.onclick = () => wsAsk("选我最近的一盘棋, 讲给我听");
        actions.append(next, record);
        card.append(actions);
        rows.push(card);
    }
    const recent = (data.recent_courses || []).filter(c => c.status === "ready").slice(0, 3);
    if (recent.length && !cont) {
        const card = node("div", null, "ws-card");
        card.append(node("p", "已有课程", "ws-card-title"));
        for (const course of recent) {
            const line = node("div", null, "ws-task-line");
            line.append(node("span", course.title, "muted"));
            const open = node("button", "打开", "button secondary compact");
            open.type = "button";
            open.onclick = () => {
                location.hash = "#courses/" + encodeURIComponent(course.course_id);
            };
            line.append(open);
            card.append(line);
        }
        rows.push(card);
    }
    if (plan && rows.length > 2) {
        const more = node("details", null, "ws-extra");
        more.append(node("summary", "其他学习与记录"));
        for (const row of rows.splice(2)) {
            if (row.classList.contains("ws-active-tasks")) rows.push(row);
            else more.append(row);
        }
        if (more.children.length > 1) rows.push(more);
    }
    rows.unshift(...pending);
    box.replaceChildren(...(rows.length ? rows : [node("p", "告诉教练你想学什么。", "empty")]));
    if (pending.length) box.scrollTop = 0;
}

/* 快捷入口与自然语言走同一条发送路径 (coach.js): 填入输入框并发送。 */
function wsAsk(text) {
    const input = $("ws-coach-question");
    if (input) input.value = text;
    // 列表/历史页点快捷卡: 在新讨论里发送, 不误投到上次打开的会话 (§2.1)。
    if ((app.coach.mode === "list" || app.coach.mode === "history")
            && typeof coachNewSession === "function") {
        saveWsAttachState();
        coachNewSession();
        if (input) input.value = text;
        restoreWsAttachState("new");
        history.replaceState(null, "", "#coach/thread/new");
        renderWsMode("new");
    }
    if (typeof coachBusyOrSend === "function") {
        coachBusyOrSend(text).catch(error => notice(error.message, true));
    }
    if (input) input.focus();
}

/* 讨论对象下拉: 综合学习 / 已有课程 / 正在做的题。选中后写入面板上下文,
 * 下一条消息冻结该引用 (§4.3); 课程只带 course_id+version, 不切 Thread。 */
function renderWsAttach(packet) {
    const select = $("ws-attach");
    if (!select) return;
    const keep = app.coach.attachKey || "";
    select.replaceChildren();
    const general = option("", "不添加引用");
    select.append(general);
    for (const course of (packet?.recent_courses || [])) {
        if (course.status !== "ready") continue;
        select.append(option("course:" + course.course_id + ":" + course.version,
            "课程: " + course.title));
    }
    if (app.question?.id) {
        select.append(option("question:" + app.question.id, "当前习题"));
    }
    if (keep && ![...select.options].some(item => item.value === keep)) {
        select.append(option(keep, keep.startsWith("record:") ? "所选棋谱" : "已选学习资料"));
    }
    select.value = keep;
    syncWsReference();
    select.onchange = () => {
        syncWsReference();
        app.coach.attachKey = select.value;
        const attach = {};
        const [kind, ...rest] = select.value.split(":");
        if (kind === "course" && rest[0]) {
            attach.course_id = rest[0];
            if (rest[1]) attach.course_version = Number(rest[1]) || rest[1];
        } else if (kind === "record" && rest[0]) {
            attach.record_id = rest.join(":");
        } else if (kind === "question" && rest[0]) {
            attach.question_id = rest[0];
        }
        app.coach.attach = attach;
        saveWsAttachState();
        restoreWsAttachState(wsCurrentAttachKey());
    };
}

function syncWsReference() {
    const select = $("ws-attach");
    const label = $("coach-context");
    label.parentElement.hidden = !select.value;
    label.textContent = select.value ? select.selectedOptions[0]?.textContent || "" : "";
}

async function loadCoach(route) {
    route = route || {mode: "list"};
    if (typeof coachPanel === "undefined") {   // coach.js 尚未执行时延后重试一次
        setTimeout(() => loadCoach(route).catch(error => notice(error.message, true)), 0);
        return;
    }
    const request = ++app.coach.request;
    // 会话内导航只加载选中的讨论，右栏沿用现有进度与展开状态。
    let workspace = app.coach.workspace;
    if (!route.withinCoach || !workspace || !app.overview) {
        const [overview, sessions, stats, data] = await Promise.all([
            api(), api("/coach/sessions"), api("/records-stats"),
            api("/coach/workspace").catch(() => null)]);
        if (request !== app.coach.request) return;
        setOverview(overview);
        app.coach.sessions = sessions.sessions;
        app.coach.stats = stats;
        renderCoachProfile();
        workspace = data;
    } else {
        api("/coach/workspace").then(fresh => {
            if (request !== app.coach.request || app.coach.workspace !== workspace) return;
            if (JSON.stringify(fresh) !== JSON.stringify(workspace)) {
                workspace = fresh;
                renderWorkspaceHome(fresh);
            }
        }).catch(() => {});
    }
    startWsPoll();
    const mode = route.mode || "list";
    // 列表/历史: 只绑定视图不解析会话 (§6.4 打开列表不创建空 Thread)。
    if (mode === "list" || mode === "history") {
        // 列表页直接发送 = 新讨论: 面板切到 "new" 草稿态 (旧会话存档保留)。
        if (!(coachPanel.prefix === "ws" && coachPanel.sessionKey === "new")) {
            saveWsAttachState();
            coachNewSession();
        } else {
            coachPanel.viewSeq = (coachPanel.viewSeq || 0) + 1;
        }
        restoreWsAttachState("new");
        renderWsMode(mode);
        await refreshWsRecent().catch(() => {});
        if (request !== app.coach.request || app.coach.mode !== mode) return;
        if (mode === "history") {
            const searchEl = $("ws-search");
            if (searchEl) searchEl.value = app.coach.history.search || "";
            await refreshWsHistory(true).catch(() => {});
            if (request !== app.coach.request || app.coach.mode !== mode) return;
            const list = $("ws-history-list");
            if (list) list.scrollTop = app.coach.historyScroll || 0;
        }
        renderWorkspaceHome(workspace);
        renderWsAttach(workspace);
        restoreWsAttachState("new");
        renderCoach();
        return;
    }
    if (mode === "new") {
        if (!(coachPanel.prefix === "ws" && coachPanel.sessionKey === "new")) {
            saveWsAttachState();
            coachNewSession();
        }
        restoreWsAttachState("new");
        renderWsMode("new");
        renderWorkspaceHome(workspace);
        if (app.coach.pendingRecord) {
            const row = app.coach.pendingRecord;
            app.coach.pendingRecord = null;
            app.coach.attachByThread.new = {attach: {record_id: row.id}, attachKey: "record:" + row.id};
            restoreWsAttachState("new");
            const input = $("ws-coach-question");
            if (!input.value) input.value = "请复盘《" + row.title + "》，指出最该改进的三手，并写成笔记。";
            input.focus();
        }
        renderWsAttach(workspace);
        restoreWsAttachState("new");
        renderCoach();
        return;
    }
    if (mode === "detail" && route.threadId) {
        const threadId = route.threadId;
        const alreadyOpen = coachPanel.prefix === "ws"
            && coachPanel.thread?.thread_id === threadId
            && coachPanel.historyLoadedFor === threadId;
        if (!alreadyOpen) {
            saveWsAttachState();
            try {
                await coachOpenThread(threadId);
            } catch (error) {
                if (request !== app.coach.request) return;
                notice("这条会话已失效或无权打开: " + error.message, true);
                location.hash = "#coach";
                return;
            }
            if (request !== app.coach.request) return;
            restoreWsAttachState(threadId);
        }
        renderWsMode("detail");
        if (!alreadyOpen) {
            const thread = $("ws-coach-thread");
            thread.scrollTop = coachPanel.scrollTop ?? thread.scrollHeight;
        }
        if (app.coach.returnHash === "#coach/history/all") {
            const hist = $("ws-history-list");
            if (hist) hist.scrollTop = app.coach.historyScroll || 0;
        }
        renderWorkspaceHome(workspace);
        renderWsAttach(workspace);
        restoreWsAttachState(threadId);
        // 恢复该会话的任务跟随 (§6.4): 面板存档里有 taskId 时在绑定时已续轮询;
        // 没有则按服务端最新任务补一次展示, 不重复订阅同一 Run。
        if (coachPanel.taskId && !coachPanel.taskTimer) coachWatchTask();
        renderCoachTitle();
        refreshWsRecent().catch(() => {});
        return;
    }
    // legacy: 旧文件会话深链接保持只读存档语义 (主对话走默认 Thread)。
    coachBind("ws", "general");
    coachPanel.context = {...coachPanel.context};
    for (const key of ["course_id", "course_version", "question_id", "record_id",
                         "practice_session_id", "practice_state"]) {
        delete coachPanel.context[key];
    }
    Object.assign(coachPanel.context, app.coach.attach || {});
    await coachResolve(coachPanel.context || {}).catch(error => notice(error.message, true));
    renderWsMode("legacy");
    renderWorkspaceHome(workspace);
    renderWsAttach(workspace);
    if (route.sessionId && app.coach.sessions.some(row => row.id === route.sessionId)) {
        const archive = $("coach-archive");
        if (archive) archive.open = true;
        await fetchCoachSession(route.sessionId, request);
        renderCoach();
        return;
    }
    renderCoach();
}

/* 新会话 (§2.1): 先进空白草稿态, 首条消息成功提交才建会话并进入历史。 */
async function newCoachTopic() {
    if (app.coach.mode === "history") app.coach.returnHash = "#coach/history/all";
    if (coachPanel.sessionKey !== "new") {
        saveWsAttachState();
        coachNewSession();
    }
    restoreWsAttachState("new");
    history.replaceState(null, "", "#coach/thread/new");
    renderWsMode("new");
    const input = $("ws-coach-question");
    if (input) input.focus();
}

async function toggleOwnership() {
    const match = app.match;
    if (!match) return;
    if (app.ownership) {
        app.ownership = null;
        app.ownershipNote = "";
        renderMatch();
        return;
    }
    const data = await api(gamePath(match.id) + "/score", {visits: 100});
    if (app.match?.id !== match.id) return;
    if (!data.ownership) throw new Error(data.engine?.error || "KataGo 没有返回形势图");
    app.ownership = data.ownership;
    const lead = data.engine?.score_lead;
    app.ownershipNote = "形势判断：" + (typeof lead === "number" ?
        (lead >= 0 ? "黑方领先约 " : "白方领先约 ") + Math.abs(lead).toFixed(1) + " 目" : "已叠加 KataGo 归属图");
    renderMatch();
}

async function resignMatch(color) {
    const match = app.match;
    const data = await api(gamePath(match.id) + "/resign", {color, if_version: match.state.version});
    $("resign-choice").hidden = true;
    notice("已记录认输：" + resultName(data.result));
    await openMatch(match.id);
    await refreshOverview();
}

async function terminateMatch() {
    const match = app.match;
    if (!match) return;
    const data = await api(gamePath(match.id) + "/terminate", {if_version: match.state.version});
    $("terminate-choice").hidden = true;
    notice("已终止对局：" + resultName(data.result));
    await openMatch(match.id);
    await refreshOverview();
}

const scoreThreshold = size => ({9: 20, 13: 40, 19: 60}[size] || 40);

async function openScore() {
    const match = app.match;
    if (!match) return;
    const data = await api(gamePath(match.id) + "/score", {});
    app.score = {game: match.id, data, dead: [...(data.dead || [])], manual: false};
    $("score-error").hidden = true;
    renderScore();
    if (!$("score-dialog").open) $("score-dialog").showModal();
}

function renderScore() {
    const score = app.score;
    if (!score) return;
    const data = score.data;
    scoreBoard.render({size: data.size, board: data.board, last_move: null},
        {playable: true, dead: score.dead, owner: data.owner});
    $("score-b-stones").textContent = data.black.stones;
    $("score-w-stones").textContent = data.white.stones;
    $("score-b-territory").textContent = data.black.territory;
    $("score-w-territory").textContent = data.white.territory;
    $("score-b-total").textContent = data.black.total;
    $("score-w-total").textContent = data.white.total;
    $("score-summary").textContent = resultName(data.result) + " · 黑 " + data.black.total +
        " : 白 " + data.white.total + "（贴目 " + data.komi + "）";
    renderScoreVerdict(data.verdict);
    $("score-apply").textContent = data.game_over ? "写入结果并结束对局" : "结束对局并写入结果";
    delete $("score-apply").dataset.armed;
    $("score-engine").textContent = score.manual ?
        "已按你的标记重新点目，点“恢复建议”可回到 KataGo 的判断。" :
        data.engine?.used ?
        "KataGo 已给出死子建议，点棋子可改判。" :
        (data.engine?.error ? "未能调用 KataGo：" + data.engine.error + "。请手工点选死子。" : "请手工点选死子。");
}

async function toggleDead(coord) {
    const score = app.score;
    if (!score) return;
    const board = score.data.board;
    const x = columns.indexOf(coord[0]);
    const y = score.data.size - Number(coord.slice(1));
    if (!board[y]?.[x]) return;
    const group = stoneGroup(board, x, y).map(([gx, gy]) => scoreBoard.coordinate([gx, gy]));
    const dead = new Set(score.dead);
    const remove = dead.has(coord);
    for (const item of group) {
        if (remove) dead.delete(item);
        else dead.add(item);
    }
    // 带上一次 KataGo 的归属, 手工改死子后不必再调一次引擎就能继续判断终局。
    const data = await api(gamePath(score.game) + "/score",
        {dead: [...dead], ownership: score.data.ownership});
    score.data = data;
    score.dead = data.dead;
    score.manual = true;
    renderScore();
}

function stoneGroup(board, x, y) {
    const size = board.length;
    const color = board[y][x];
    const seen = new Set([x + "," + y]);
    const stack = [[x, y]];
    const group = [];
    while (stack.length) {
        const [cx, cy] = stack.pop();
        group.push([cx, cy]);
        for (const [nx, ny] of [[cx - 1, cy], [cx + 1, cy], [cx, cy - 1], [cx, cy + 1]]) {
            if (nx < 0 || ny < 0 || nx >= size || ny >= size) continue;
            if (board[ny][nx] !== color || seen.has(nx + "," + ny)) continue;
            seen.add(nx + "," + ny);
            stack.push([nx, ny]);
        }
    }
    return group;
}

const verdictLabels = {finished: "已终局", settled: "可以终局", nearly: "接近终局",
    open: "未收敛", unknown: "无法判断"};

const memoryLabels = {opening: "开局战略", groups: "关键棋块", objective: "当前目标",
    threats: "对手威胁", plan: "备选变化"};

function renderMemory(convs) {
    const box = $("match-memory-text");
    const rows = [];
    let count = 0;
    for (const color of ["b", "w"]) {
        const memory = convs[color]?.memory || {};
        const lines = Object.entries(memoryLabels)
            .filter(([key]) => memory[key])
            .map(([key, label]) => [label, memory[key]]);
        if (!lines.length) continue;
        count += lines.length;
        const block = node("div", null, "memory-side");
        block.append(node("strong", colors[color] + "方"));
        const list = node("ol");
        list.append(...lines.map(([label, text]) => node("li", label + "：" + text)));
        block.append(list);
        rows.push(block);
    }
    $("match-memory").hidden = !rows.length;
    $("match-memory-size").textContent = rows.length ? count + " 条" : "";
    box.replaceChildren(...rows);
}

function renderScoreVerdict(verdict) {
    const box = $("score-verdict");
    box.dataset.status = verdict?.status || "unknown";
    const head = node("p", null, "verdict-head");
    head.append(node("span", verdictLabels[verdict?.status] || "无法判断", "verdict-badge"),
        node("strong", verdict?.text || ""));
    const rows = [head];
    if (verdict?.contested?.length) {
        rows.push(node("p", "归属未定：" + verdict.contested.join("、") +
            (verdict.contested.length >= 24 ? " 等" : ""), "muted"));
    }
    if (verdict?.dame) rows.push(node("p", "单官 " + verdict.dame + " 个", "muted"));
    if (verdict?.dead) rows.push(node("p", "已判死子 " + verdict.dead + " 颗", "muted"));
    box.replaceChildren(...rows);
}

async function applyScore(button) {
    const score = app.score;
    if (!score.data.game_over && !button.dataset.armed) {
        button.dataset.armed = "true";
        button.textContent = "确认结束对局？";
        setTimeout(() => {
            delete button.dataset.armed;
            button.textContent = score.data.game_over ? "写入结果并结束对局" : "结束对局并写入结果";
        }, 5000);
        return;
    }
    const data = await api(gamePath(score.game) + "/result", {result: score.data.result});
    $("score-dialog").close();
    app.score = null;
    notice("已写入结果：" + resultName(data.result));
    await openMatch(score.game);
    await refreshOverview();
}

function selectAnswer(coord) {
    if (!app.question || app.solution || app.answerLocked) return;
    const x = columns.indexOf(coord[0]);
    const y = app.question.state.size - Number(coord.slice(1));
    if (app.question.state.board[y][x]) return;
    app.selection = coord;
    renderQuestion();
}

function renderQuestion() {
    const question = app.question;
    const solution = app.solution;
    puzzleBoard.render(solution?.state || question?.state,
        {playable: Boolean(question && !solution && !app.answerLocked),
        selected: app.selection, markers: solution?.branches});
    $("question-title").textContent = question ? question.topic : (app.practiceUnit ? app.practiceUnit.topic : "习题棋盘");
    $("question-text").textContent = question ? question.question :
        app.practiceUnit ? "从题目列表中选择一题开始。" : "";
    $("question-rank").hidden = !question;
    if (question) $("question-rank").textContent = rankLabel(question.rank);
    $("question-turn").textContent = !question ? "等待选题" : solution ? colors[solution.state.turn] + "方下一手" :
        colors[question.state.turn] + "先" + (app.answerLocked ? " · 已答对，可看解答或下一题" :
        (app.selection ? " · 已选 " + app.selection : ""));
    $("next-question").textContent = "下一题";
    $("solution-panel").hidden = !solution;
    $("branches").replaceChildren();
    if (solution) {
        $("solution-back").disabled = solution.parent == null;
        for (const branch of solution.branches) {
            const button = node("button", colors[branch.color] + " " + branch.coord +
                (branch.mark ? " · " + statuses[branch.mark] : ""), "button secondary compact branch");
            button.type = "button";
            button.dataset.mark = branch.mark;
            button.onclick = () => busy(button, () => showSolution(branch.id));
            $("branches").append(button);
        }
        if (!solution.branches.length) $("branches").append(node("p", "已到变化末尾。", "empty"));
    }
    renderPracticeCurrent();
    // 同步习题教练的当前讨论对象 (题目/已选点/作答状态); 未绑定时只刷新标签。
    if (typeof syncPracticeAgentContext === "function") syncPracticeAgentContext();
    syncButtons();
}

async function showSolution(index) {
    app.solution = await api("/solution", {id: app.question.id, node: index});
    renderQuestion();
}

async function submitAnswer() {
    const solutionShownBefore = Boolean(app.solution);
    const data = await api("/answer", {id: app.question.id, move: app.selection});
    // 题单作答同步记入题单 attempt + 学习事件 (两处共用同一进度, MC-18)。
    const assignment = app.assignment;
    if (assignment && (assignment.problem_ids || []).includes(app.question.id)) {
        if (!app.assignmentAnswered) app.assignmentAnswered = new Set();
        app.assignmentAnswered.add(app.question.id);
        const statusNow = data.result.status;
        api("/coach/assignments/" + encodeURIComponent(assignment.assignment_id) + "/attempts", {
            problem_id: app.question.id,
            request_id: "asg-" + assignment.assignment_id + "-" + app.question.id + "-" +
                Date.now() + "-" + Math.random().toString(16).slice(2, 8),
            correct: statusNow === "correct",
            hint_level: solutionShownBefore ? 1 : 0
        }).catch(() => {});
    }
    const feedback = $("answer-feedback");
    const status = data.result.status;
    feedback.hidden = false;
    feedback.dataset.tone = status === "correct" ? "info" : "error";
    feedback.textContent = data.solution ?
        statuses[status] + " · 参考首手 " + data.result.answers.join("、") +
            (status === "correct" ? " · 本题已锁定" : " · 可重新选点再交，或点「查看答案」") :
        data.result.reason || "此处无法落子，请重新选择。";
    // 先记下判分反馈: 紧接着的 refreshOverview 会重开本题, openExercise 据此恢复反馈
    // (答对锁定不重答, 答错可重选), 不再被概览刷新链路重新隐藏。
    app.answerFeedback = {id: app.question.id, status, tone: feedback.dataset.tone,
        text: feedback.textContent, solution: data.solution || null};
    app.answerLocked = status === "correct";
    app.solution = data.solution || null;
    app.selection = null;
    renderQuestion();
    // renderQuestion 不碰反馈元素, 但重申一次确保背面刷新间隙也可见。
    feedback.hidden = false;
    if (data.solution) {
        const unit = app.practiceUnit;
        if (unit?.rank) app.unitSetCache.delete(unitSetKey(unit.rank, unit.unit));
        await refreshOverview();
    }
}

function syncBenchProgressStrip() {
    const strip = $("bench-progress-strip");
    if (!strip) return;
    const build = app.view === "bench" && app.benchMode === "build";
    strip.hidden = build || ($("bench-progress").hidden && $("bench-live").hidden);
}

function applyBenchMode() {
    const build = app.view === "bench" && app.benchMode === "build";
    const reportMode = app.view === "bench" && Boolean(app.benchReportMode) && !build;
    $("bench-head").hidden = build;
    $("builder-pane").hidden = !build;
    $("evaluation-pane").hidden = build || reportMode;
    $("bench-report-pane").hidden = !reportMode;
    syncBenchProgressStrip();
}

function showReportQuestion(index, focus = false) {
    const row = app.report.results[index];
    $("report-detail").hidden = !row;
    if (!row) return;
    for (const button of $("report-content").querySelectorAll(".report-topic")) {
        const selected = Number(button.dataset.question) === index;
        button.setAttribute("aria-pressed", String(selected));
        button.closest("tr").classList.toggle("selected", selected);
    }
    $("report-question-title").textContent = "第 " + (index + 1) + " 题 · " + row.topic;
    $("report-question-text").textContent = row.question;
    $("report-rank").hidden = !row.rank;
    if (row.rank) $("report-rank").textContent = rankLabel(row.rank);
    $("report-position").hidden = !row.position;
    if (row.position) {
        const markers = row.answers.map(coord => ({coord, mark: "correct"}));
        if (row.move) markers.push({coord: row.move, mark: row.status === "correct" ? "correct" : "wrong", ring: true});
        reportBoard.render(row.position, {markers});
        $("report-board-caption").textContent = row.position.size + " 路 · " + colors[row.position.turn] +
            "先 · 绿点为参考，圆圈为提交落点";
    }
    $("report-verdict-status").textContent = statuses[row.status] || row.status;
    $("report-verdict-status").className = "report-mark " + row.status;
    $("report-move").textContent = row.move || row.submitted || "—";
    $("report-expected").textContent = row.answers.join("、") || "—";
    $("report-reason").textContent = row.reason || "这份报告未保存判分依据。";
    $("report-answer-note").hidden = !row.answer_note;
    $("report-answer-note").textContent = row.answer_note || "";
    $("report-explanation").hidden = !row.explanation;
    $("report-explanation").querySelector("p").textContent = row.explanation || "";
    const reasoning = $("report-reasoning");
    reasoning.hidden = !row.reasoning;
    reasoning.open = false;
    reasoning.querySelector("pre").textContent = row.reasoning || "";
    $("report-reasoning-empty").hidden = Boolean(row.reasoning);
    if (focus) $("report-detail").scrollIntoView({block: "nearest"});
}

function categorySummaryLine(report) {
    const grouped = new Map();
    for (const row of report.results || []) {
        const name = row.category || row.topic || "未分类";
        const cell = grouped.get(name) || {correct: 0, total: 0};
        cell.total += 1;
        cell.correct += row.status === "correct" ? 1 : 0;
        grouped.set(name, cell);
    }
    if (!grouped.size) return "";
    return "分类得分：" + [...grouped].map(([name, v]) =>
        name + " " + v.correct + "/" + v.total + "（" +
        (v.total ? (v.correct / v.total * 100).toFixed(1) : "0.0") + "%）").join(" · ");
}

function renderReport(report) {
    app.report = report;
    $("report-export").hidden = false;
    $("report-delete").hidden = false;
    $("report-delete").textContent = "删除报告";
    delete $("report-delete").dataset.armed;
    $("report-delete").classList.remove("armed");
    $("report-rerun").hidden = !report.total;
    const content = $("report-content");
    const count = node("strong", report.correct + " / " + report.total, "score");
    const usage = report.usage ? " · " + report.usage.reported_total_tokens.toLocaleString()
        + " tokens（词元，模型输出文字的计量）" : "";
    const subhead = node("p", report.model + " · " + (effortLabels[report.model_config?.effort] || "旧测评") +
        " · " + dateText(report.created) + usage, "assessment muted");
    const identity = node("p", report.benchmark ? report.benchmark.name + " · 版本 " + report.benchmark.version +
        " · " + report.benchmark.protocol.max_output_tokens.toLocaleString() + " tokens / 题 · 每题一次作答" :
        "历史抽样测评", "assessment muted");
    const table = node("table");
    const headers = node("tr");
    for (const label of ["题目 / 题型", "作答", "参考", "结果"]) headers.append(node("th", label));
    const head = node("thead");
    head.append(headers);
    const body = node("tbody");
    for (const [index, row] of report.results.entries()) {
        const line = node("tr");
        const question = node("td");
        const pick = node("button", (index + 1) + ". " + row.topic, "report-topic");
        pick.type = "button";
        pick.dataset.question = index;
        pick.onclick = () => showReportQuestion(index, true);
        question.append(pick, node("p", row.question, "muted"));
        const verdict = node("td");
        verdict.append(node("span", statuses[row.status] || row.status, "report-mark " + row.status));
        if (row.status === "illegal" && row.reason) verdict.append(node("p", row.reason, "muted"));
        line.append(question, node("td", row.move || row.submitted || "—"),
            node("td", row.answers.join("、")), verdict);
        body.append(line);
    }
    table.append(head, body);
    const catLine = categorySummaryLine(report);
    content.replaceChildren(count, subhead, identity,
        ...(catLine ? [node("p", catLine, "assessment muted")] : []), table);
    showReportQuestion(0);
    syncButtons();
    if (app.comparisonResults?.length) renderLeaderboard();   // 高亮当前报告在排行榜中的行
}

async function openReport(id, navigate = true) {
    if (navigate) {
        const hash = "#bench/report/" + encodeURIComponent(id);
        if (location.hash !== hash) {
            location.hash = hash;
            return;
        }
    }
    renderReport(await api("/reports/" + encodeURIComponent(id)));
}

function showBenchProgress(message, error = false) {
    const target = $("bench-progress");
    target.hidden = !message;
    target.textContent = message;
    target.dataset.tone = error ? "error" : "info";
    syncBenchProgressStrip();
}

function renderLiveThinking(current) {
    $("bench-live").hidden = !current;
    if (!current) { syncBenchProgressStrip(); return; }
    const title = $("bench-live-title");
    title.textContent = "第 " + current.number + " 题 · 实时推理";
    $("bench-live-question").textContent = current.question;
    const text = $("bench-live-thinking");
    const changedQuestion = text.dataset.question !== current.id;
    const atEnd = text.scrollHeight - text.scrollTop - text.clientHeight < 30;
    text.dataset.question = current.id;
    text.textContent = current.reasoning || "等待模型输出推理…";
    if (changedQuestion || atEnd) text.scrollTop = text.scrollHeight;
    syncBenchProgressStrip();
}

async function runBench(reportId = null) {
    const params = reportId ? {report: reportId} : {benchmark: $("benchmark-select").value};
    const data = await api("/bench", {...params, model_config: app.overview.model_config});
    app.job = data.job;
    sessionStorage.setItem("go-studio-job", data.job);
    showBenchProgress("测评运行中，完成后会显示逐题评分。");
    pollBench();
}

/* 并行列表: 把选择器当前选中的模型/强度逐个加入, 再一次提交给服务端同时跑。 */
function benchRunning() {
    return Boolean(app.job) || Boolean(app.benchJobs?.length);
}

function renderBenchParallel() {
    const list = $("bench-parallel-list");
    if (!list) return;
    if (!app.benchParallel.length) {
        list.replaceChildren(node("p", "还没有加入模型。先选好模型与强度，点「加入当前模型」。", "muted"));
    } else {
        list.replaceChildren(...app.benchParallel.map((config, index) => {
            const row = node("div", null, "bench-parallel-row");
            row.append(node("span", modelLabel(config.model) + " · " +
                (effortLabels[config.effort] || config.effort || ""), null));
            const remove = node("button", "×", "builder-row-remove");
            remove.type = "button";
            remove.setAttribute("aria-label", "移除并行列表中的 " + modelLabel(config.model));
            remove.onclick = () => {
                app.benchParallel.splice(index, 1);
                renderBenchParallel();
                syncButtons();
            };
            row.append(remove);
            return row;
        }));
    }
    const start = $("bench-parallel-start");
    start.disabled = !app.benchParallel.length || benchRunning() ||
        !app.overview?.provider_ready || !$("benchmark-select").value;
    start.textContent = app.benchParallel.length ?
        "开始并行测评（" + app.benchParallel.length + " 个模型）" : "开始并行测评";
}

function addBenchParallelModel() {
    const config = app.overview?.model_config;
    if (!config?.model) {
        notice("模型还在加载中，请稍候再加入。", true);
        return;
    }
    const entry = app.overview.models?.find(row => row.id === config.model);
    const candidate = {model: config.model,
        effort: config.effort || highestEffort(entry?.efforts)};
    if (app.benchParallel.some(item => item.model === candidate.model &&
            item.effort === candidate.effort)) {
        notice("该模型与强度已在并行列表中。", true);
        return;
    }
    if (app.benchParallel.length >= 8) {
        notice("并行列表最多加入 8 个模型，与服务端上限一致。", true);
        return;
    }
    app.benchParallel.push(candidate);
    notice("已加入 " + modelLabel(candidate.model) + "，共 " + app.benchParallel.length + " 个模型。");
    renderBenchParallel();
    syncButtons();
}

async function runBenchParallel() {
    const data = await api("/bench", {benchmark: $("benchmark-select").value,
        model_configs: app.benchParallel});
    app.benchJobs = (data.jobs || []).map((id, index) => ({id,
        model: data.model_configs?.[index]?.model, effort: data.model_configs?.[index]?.effort}));
    sessionStorage.setItem("go-studio-bench-jobs", JSON.stringify(app.benchJobs));
    showBenchProgress("并行测评运行中 · " + app.benchJobs.length + " 个模型同时进行。");
    syncButtons();
    pollBench();
}

async function pollBench() {
    const tracked = app.benchJobs?.length ? [...app.benchJobs]
        : (app.job ? [{id: app.job}] : []);
    if (!tracked.length) return;
    try {
        const results = [];
        for (const entry of tracked) {
            const job = await api("/jobs/" + encodeURIComponent(entry.id));
            results.push({entry, job});
        }
        const running = results.filter(item => item.job.status === "running");
        if (running.length) {
            if (tracked.length > 1) {
                const finished = results.length - running.length;
                const doneTotal = results.reduce((sum, item) => sum + (item.job.done || 0), 0);
                const allTotal = results.reduce((sum, item) => sum + (item.job.total || 0), 0);
                showBenchProgress("并行测评运行中 · " + running.length + " 个模型进行中 · 已完成 " +
                    finished + "/" + tracked.length + " 个模型 · " + doneTotal + "/" + allTotal + " 题");
            } else {
                showBenchProgress("测评运行中 · 已完成 " + running[0].job.done +
                    " / " + running[0].job.total + " 题");
            }
            renderLiveThinking(running[0].job.current);
            setTimeout(pollBench, 750);
            return;
        }
        const errors = results.filter(item => item.job.status === "error")
            .map(item => item.job.error || "测评失败");
        if (tracked.length === 1 && !errors.length) {
            await openReport(tracked[0].id);
            showBenchProgress("");
        } else {
            showBenchProgress(errors.length ?
                (tracked.length > 1 ? "并行测评结束，部分模型失败：" + errors.join("；") : errors[0]) :
                "并行测评完成，排行榜已更新。", errors.length > 0);
        }
        await refreshOverview();
        await loadComparisons();
    } catch (error) {
        showBenchProgress(error.message, true);
    }
    renderLiveThinking(null);
    sessionStorage.removeItem("go-studio-job");
    sessionStorage.removeItem("go-studio-bench-jobs");
    app.job = null;
    app.benchJobs = [];
    syncButtons();
}

async function exportQuestions() {
    const data = await api("/bench", {benchmark: $("benchmark-select").value,
        model_config: app.overview.model_config, mode: "export"});
    app.exportedBenchmark = data.benchmark.id;
    sessionStorage.setItem("go-studio-export-benchmark", data.benchmark.id);
    app.exportIds = data.questions.map(question => question.id);
    sessionStorage.setItem("go-studio-export", JSON.stringify(app.exportIds));
    $("bench-file-hint").textContent = "已导出 " + data.benchmark.name + "。按题卷中的 answer_format 返回答卷。";
    fileDownload("go-bench-questions.json", data);
}

async function importAnswers(file) {
    let answers;
    try {
        answers = JSON.parse(await file.text());
    } catch {
        throw new Error("答卷需要是有效的 JSON 对象");
    }
    if (!answers || typeof answers !== "object" || Array.isArray(answers)) throw new Error("请选择 JSON 答卷对象");
    const benchmark = answers.benchmark || app.exportedBenchmark;
    if (!benchmark) throw new Error("答卷需要包含导出题卷的 benchmark ID");
    renderReport(await api("/grade", {benchmark, model: answers.model || "Harness",
        effort: answers.effort || "unspecified", answers: answers.answers || answers}));
    await refreshOverview();
    await loadComparisons();
}

function percent(good, total) {
    return total ? Math.round(good / total * 100) + "%" : "—";
}

function renderTraining(data) {
    $("coach-quiz-metrics").replaceChildren(...[["答题次数", data.total], ["正确次数", data.correct],
        ["答题正确率", percent(data.correct, data.total)]].map(([label, value]) => {
        const card = node("div", null, "coach-metric");
        card.append(node("span", label), node("strong", value));
        return card;
    }));
    const topics = [...data.topics].sort((a, b) => a.correct / a.total - b.correct / b.total);
    $("topic-results").replaceChildren(...topics.map(topic => {
        const row = node("div", null, "topic-result");
        const progress = node("progress");
        progress.max = topic.total;
        progress.value = topic.correct;
        progress.setAttribute("aria-label", topic.topic + "正确率");
        row.append(node("span", topic.topic), node("span", topic.correct + " / " + topic.total), progress);
        return row;
    }));
    if (!topics.length) $("topic-results").append(node("p", "完成习题后显示各题型成绩。", "empty"));
    const pane = $("coach-plan");
    const plan = data.plan;
    if (!plan) {
        pane.replaceChildren(node("p", "完成习题后，即可生成个人训练计划。", "empty"));
        return;
    }
    const days = plan.plan.map(day => {
        const item = node("section", null, "day");
        item.append(node("h3", "第 " + day.day + " 天 · " + day.focus), node("p", day.practice),
            node("p", "达标条件 · " + day.success, "muted"));
        return item;
    });
    pane.replaceChildren(node("p", "依据最近 " + plan.sample + " 次答题 · " + dateText(plan.created), "muted"),
        node("p", plan.assessment, "assessment"), ...days);
}

function syncButtons() {
    const status = app.overview;
    const ready = Boolean(status?.provider_ready);
    const enable = (id, active) => {
        if (!$(id).hasAttribute("aria-busy")) $(id).disabled = !active;
    };
    enable("answer", app.selection && !app.solution && !app.answerLocked);
    enable("solution-back", app.solution?.parent != null);
    enable("bench-start", ready && !benchRunning() && $("benchmark-select").value);
    enable("report-rerun", ready && !benchRunning() && app.report?.total);
    renderBenchParallel();
    enable("bench-import", true);
    const list = app.exercises || [];
    const index = list.findIndex(item => item.no === app.exerciseNo);
    enable("prev-question", index > 0);
    enable("next-question", index >= 0 && index < list.length - 1);
    enable("show-answer", Boolean(app.question) && !app.solution);
    enable("benchmark-save", app.selectedQuestions.size > 0);
    enable("coach-generate", ready && status?.training.total);
    enable("match-comment-generate", ready && Boolean(app.match?.state));
    enable("auto-start", ready);
    enable("records-analyze", Boolean(status?.katago) && !app.recordsJob);
    enable("records-reanalyze", Boolean(status?.katago) && !app.recordsJob && Boolean(app.recordsDetail));
    enable("records-comment-generate", ready && Boolean(app.recordsDetail && app.recordsView?.state)
        && !app.recordsTrialMode);
    enable("ws-coach-send", ready);
    enable("practice-coach-send", ready);
    const match = app.match;
    const live = Boolean(match) && !match.state.game_over;
    enable("ownership-toggle", Boolean(match) && Boolean(status?.katago));
    const scoreSize = match?.state.size;
    const scoreReady = Boolean(match) && !app.matchBusy && (match.state.game_over ||
        match.state.move_number >= scoreThreshold(scoreSize));
    enable("score-open", scoreReady);
    $("score-open").title = !match ? "" : scoreReady ? "点目并判断能否终局"
        : "满 " + scoreThreshold(scoreSize) + " 手后才能点目";
    // 禁用原因不只放 title 里 (触屏看不到): 直接显示一行说明。
    const scoreNote = $("score-open-note");
    scoreNote.hidden = !match || scoreReady || Boolean(match.state.game_over);
    scoreNote.textContent = scoreNote.hidden ? "" :
        "终局点目要等满 " + scoreThreshold(scoreSize) + " 手后才能用（当前第 "
        + match.state.move_number + " 手）。";
    enable("resign-open", live && !app.matchBusy);
    $("resign-open").title = !match ? "" : matchHasHuman(match)
        ? "本方认输，结果记为对手中盘胜" : "本局没有真人棋手，只能终止，结果记为中止";
    enable("match-rename", Boolean(match) && !app.matchBusy);
    enable("match-remove", Boolean(match) && !app.matchBusy);
}

function connectButton(id, handler) {
    $(id).onclick = () => busy($(id), handler);
}

function providerOf(modelId) {
    const id = String(modelId || "").split(":")[0];
    return app.overview?.providers?.find(row => row.id === id);
}

function renderCoachHint() {
    const hint = $("coach-hint");
    const status = app.overview;
    if (!status) {
        hint.hidden = true;
        return;
    }
    const missing = !status.provider_ready;
    const message = missing ? "还没有配置模型提供商，无法生成训练计划。 "
        : status.training?.total ? "" : "还没有答题记录，先去 Go Bench 做几道习题。";
    hint.hidden = !message;
    hint.replaceChildren();
    if (!message) return;
    hint.append(message);
    if (missing) {
        const link = node("a", "前往设置 › 模型");
        link.href = "#settings";
        hint.append(link);
    }
}

function showSettingsTab(name, navigate = true) {
    const tab = name === "general" ? "general" : "models";
    if (navigate) {
        const hash = "#settings/" + tab;
        if (location.hash !== hash) {
            location.hash = hash;
            return;
        }
    }
    for (const button of all("[data-settings-tab]")) {
        button.setAttribute("aria-pressed", String(button.dataset.settingsTab === tab));
    }
    $("settings-general").hidden = tab !== "general";
    $("settings-models").hidden = tab !== "models";
    sessionStorage.setItem("go-studio-settings-tab", tab);
}

/* 上下文设置 (与服务端 CONTEXT_SETTING_DEFS 对齐): 键/输入框 id/默认值。
 * 范围校验以服务端为准, 这里只做必填与整数的先行检查和字段回填。 */
const CONTEXT_SETTING_FIELDS = [
    {key: "match_context_reset_tokens", id: "pref-ctx-match-reset", label: "对弈会话压缩阈值", fallback: 250000},
    {key: "match_thinking_min_tokens", id: "pref-ctx-match-thinking", label: "思考输出下限", fallback: 32768},
    {key: "match_turn_max_tokens", id: "pref-ctx-match-turn", label: "落子输出上限（基础）", fallback: 2048},
    {key: "match_reasoning_max_chars", id: "pref-ctx-match-reasoning", label: "推理展示保留（字符）", fallback: 100000},
    {key: "coach_context_window_tokens", id: "pref-ctx-coach-window", label: "教练上下文窗口（上限）", fallback: 600000},
    {key: "coach_context_keep_tokens", id: "pref-ctx-coach-keep", label: "教练摘要外保留", fallback: 64000},
    {key: "coach_summary_max_tokens", id: "pref-ctx-coach-summary", label: "教练摘要输出上限", fallback: 8000},
];

function renderContextSettings(settings) {
    const values = settings || app.overview?.context_settings || {};
    for (const field of CONTEXT_SETTING_FIELDS) {
        const input = $(field.id);
        if (!input || document.activeElement === input) continue;  // 编辑中不被概览刷新覆盖
        const value = values[field.key];
        input.value = Number.isInteger(value) ? value : field.fallback;
    }
}

function collectContextSettings() {
    const out = {};
    for (const field of CONTEXT_SETTING_FIELDS) {
        const input = $(field.id);
        const value = Number(input?.value);
        if (!input?.value.trim() || !Number.isInteger(value)) {
            throw new Error(field.label + " 必须填写整数");
        }
        out[field.key] = value;
    }
    if (out.coach_context_keep_tokens >= out.coach_context_window_tokens) {
        throw new Error("教练摘要外保留必须小于教练上下文窗口");
    }
    return out;
}

function loadPreferences() {
    const size = localStorage.getItem("go-studio-size");
    if (["9", "13", "19"].includes(size)) {
        $("pref-size").value = size;
        $("match-size").value = size;
    }
    const days = localStorage.getItem("go-studio-days");
    if (["1", "3", "5", "7"].includes(days)) {
        $("pref-days").value = days;
        $("coach-days").value = days;
    }
    if (app.overview?.identity != null) $("pref-identity").value = app.overview.identity;
    renderContextSettings();
}

function renderProviders(providers) {
    $("provider-list").replaceChildren(...providers.map(provider => {
        const card = node("div", null, "provider-card");
        const head = node("div", null, "provider-head");
        head.append(node("span", null, "provider-dot" + (provider.configured ? " ready" : "")),
            node("strong", provider.name), node("span", provider.kind_label, "provider-meta"));
        const meta = node("p", provider.configured ?
            (provider.has_key ? "已保存 API key " + provider.key_hint : "使用环境变量中的 API key") :
            "尚未填写 API key", "provider-meta");
        const chips = node("div", null, "provider-chips");
        chips.append(node("span", provider.models.length + " / " + provider.catalog.length + " 个模型已启用", "provider-chip"));
        const actions = node("div", null, "actions");
        const edit = node("button", "编辑", "button secondary compact");
        edit.type = "button";
        edit.onclick = () => openProvider(provider);
        const remove = node("button", "删除", "button secondary compact danger");
        remove.type = "button";
        remove.onclick = () => armDelete(remove, async () => {
            setOverview(await api("/providers/delete", {id: provider.id}));
            notice("已删除 " + provider.name);
        }, provider.name + " 提供商（已保存的 API key 也会一并删除）");
        actions.append(edit, remove);
        card.append(head, meta, chips, actions);
        return card;
    }));
}

function providerError(message = "") {
    $("provider-error").hidden = !message;
    $("provider-error").textContent = message;
}

function visibleProviderModels() {
    const filter = $("provider-filter").value.trim().toLowerCase();
    return app.providerDraft.catalog.filter(row => !filter || row.id.toLowerCase().includes(filter) ||
        (row.name || "").toLowerCase().includes(filter));
}

function renderProviderModels() {
    const draft = app.providerDraft;
    const rows = visibleProviderModels();
    const box = $("provider-models");
    box.replaceChildren(...rows.map(row => {
        const label = node("label", null, "model-check");
        const input = document.createElement("input");
        input.type = "checkbox";
        input.checked = draft.models.includes(row.id);
        input.onchange = () => {
            const chosen = new Set(draft.models);
            if (input.checked) chosen.add(row.id);
            else chosen.delete(row.id);
            draft.models = draft.catalog.filter(item => chosen.has(item.id)).map(item => item.id);
        };
        label.append(input, node("span", row.name && row.name !== row.id ? row.name : row.id));
        if (row.name && row.name !== row.id) label.append(node("small", row.id));
        return label;
    }));
    if (!rows.length) {
        box.append(node("p", draft.catalog.length ? "没有匹配的模型。" : "还没有模型，可刷新列表或手动添加。", "empty"));
    }
}

function openProvider(provider) {
    const kind = provider?.kind || "deepseek";
    const catalog = provider ? [...provider.catalog] : [...(app.overview?.provider_kinds?.[kind]?.catalog || [])];
    app.providerDraft = {id: provider?.id || null, catalog, clearKey: false,
        models: provider ? [...provider.models] : catalog.map(row => row.id), added: []};
    providerError();
    $("provider-title").textContent = provider ? "编辑 " + provider.name : "添加模型提供商";
    $("provider-name").value = provider?.name || "";
    $("provider-kind").value = kind;
    $("provider-base").value = provider?.base_url || app.overview?.provider_kinds?.[kind]?.base_url || "";
    $("provider-key").value = "";
    $("provider-key").disabled = false;
    const clearRow = $("provider-key-clear-row");
    const clearBox = $("provider-key-clear");
    if (clearRow) clearRow.hidden = !provider?.has_key;
    if (clearBox) clearBox.checked = false;
    $("provider-key").placeholder = provider?.has_key ?
        "已保存 " + provider.key_hint + "，留空则保持不变" : "输入 API key";
    $("provider-filter").value = "";
    $("provider-manual").value = "";
    renderProviderModels();
    $("provider-dialog").showModal();
}

async function submitProvider() {
    const draft = app.providerDraft;
    const body = {name: $("provider-name").value, kind: $("provider-kind").value,
        base_url: $("provider-base").value, models: draft.models, add_models: draft.added,
        catalog: draft.catalog};
    if (draft.id) body.id = draft.id;
    const key = $("provider-key").value.trim();
    if (key || !draft.id) body.key = key;
    // 单独清除已保存 key (新填的 key 优先, 与后端一致)。
    if (draft.clearKey && !key) body.clear_key = true;
    const before = new Set((app.overview.providers || []).map(row => row.id));
    providerError();
    const data = await api("/providers", body);
    const saved = data.providers.find(row => draft.id ? row.id === draft.id : !before.has(row.id));
    setOverview(data);
    if (saved) {
        draft.id = saved.id;
        draft.catalog = [...saved.catalog];
        draft.models = [...saved.models];
        draft.added = [];
        draft.clearKey = false;
        const clearBox = $("provider-key-clear");
        if (clearBox) clearBox.checked = false;
        $("provider-key-clear-row").hidden = !saved.has_key;
    }
    $("provider-key").value = "";
    $("provider-key").placeholder = saved?.has_key ?
        "已保存 " + saved.key_hint + "，留空则保持不变" : "输入 API key";
    return saved;
}

function routeParts() {
    const [path, query] = location.hash.slice(1).split("?");
    const [name, ...rest] = path.split("/");
    return {name, rest: rest.filter(Boolean), query: new URLSearchParams(query || "")};
}

function showView() {
    const route = routeParts();
    const name = route.name;
    const rest = route.rest;
    if (name === "commentary") {
        // 独立解说页已下线: 老链接转到对应棋谱/对局界面, 解说在那里就地生成;
        // 没指定对局时优先去当前对局 (而不是停在列表页找不到入口)。
        const target = rest[0] ? decodeURIComponent(rest[0]) : app.match?.id;
        if (target) {
            location.hash = "#match/" + encodeURIComponent(target);
        } else {
            app.pendingNotice = "还没有可解说的对局：先打开或新建一盘棋，进入对局后在右侧「局面解说」面板生成。";
            location.hash = "#match";
        }
        setTimeout(() => {
            const panel = $("match-comment-panel");
            if (panel && !panel.hidden) panel.scrollIntoView({block: "start"});
        }, 80);
        return;
    }
    const build = name === "bench" && rest[0] === "build";
    const nested = name === "match" && rest[0] ? "game" : "";
    // 课程有三种路由: 列表、课程详情、学习页。
    const courseView = name === "courses" ? (rest[0] ? "course" : "courses")
        : (name === "learn" ? "learn" : "");
    // 无效 hash 不再静默落到「对弈」: 改写地址栏到教练工作区并明确告知,
    // 免得收藏/分享的坏链接看不出自己在哪个页面。
    if (name && !Object.hasOwn(views, name)) {
        let shown = name;
        try { shown = decodeURIComponent(name); } catch { /* 保留原始片段 */ }
        app.pendingNotice = "链接地址“#" + shown + "”无法识别，已为你打开教练工作区。";
        history.replaceState(null, "", "#coach");
    }
    // 无任何深链接时默认进教练工作区 (§2.1); 已有学习/对局地址保持原位置。
    const view = build ? "bench"
        : (nested || courseView || (Object.hasOwn(views, name) ? name : "coach"));
    const enteredBuild = build && app.benchMode !== "build";
    app.benchMode = build ? "build" : "practice";
    app.benchReportMode = name === "bench" && rest[0] === "report" && Boolean(rest[1]);
    if (view === "practice") {
        const unit = Number(rest[1]);
        const exercise = Number(rest[2]);
        app.benchRoute = {level: rest[0] ? decodeURIComponent(rest[0]) : "",
            unit: unit > 0 ? Math.floor(unit) : 0,
            exercise: exercise > 0 ? Math.floor(exercise) : 0};
    }
    if (build) {
        // 建库路由的级别/题型在 query 里 (?level=..&unit=..), 之前从不解析导致选级别无反应。
        const unit = Number(route.query.get("unit"));
        app.benchRoute = {level: route.query.get("level") || "",
            unit: unit > 0 ? Math.floor(unit) : 0, exercise: 0};
    }
    if (enteredBuild) resetBuilderState();
    const previousView = app.view;
    const withinCoach = app.view === "coach" && view === "coach";
    if (app.view === "coach" && view !== "coach") {
        app.coach.request++;
        saveWsAttachState();
    }
    app.view = view;
    $("crumb").textContent = views[view];
    for (const id of Object.keys(views)) $("view-" + id).hidden = id !== view;
    const navView = view === "game" ? "match" : (view === "course" ? "courses" : view);
    for (const link of all("[data-view]")) {
        if (link.dataset.view === navView) link.setAttribute("aria-current", "page");
        else link.removeAttribute("aria-current");
    }
    applyBenchMode();
    if (view === "coach") {
        let coachRoute = {mode: "list"};
        if (rest[0] === "history") coachRoute = {mode: "history"};
        else if (rest[0] === "thread" && rest[1] === "new") coachRoute = {mode: "new"};
        else if (rest[0] === "thread" && rest[1]) {
            coachRoute = {mode: "detail", threadId: decodeURIComponent(rest[1])};
        } else if (rest[0]) {
            coachRoute = {mode: "legacy", sessionId: decodeURIComponent(rest[0])};
        }
        loadCoach({...coachRoute, withinCoach}).catch(error => notice(error.message, true));
    }
    if (view === "practice") {
        if (rest[0] === "assignments" && rest[1]) {
            openAssignment(decodeURIComponent(rest[1])).catch(error => notice(error.message, true));
        } else renderPractice();
    }
    if (view === "bench") {
        const reportId = rest[0] === "report" && rest[1] ? decodeURIComponent(rest[1]) : "";
        renderBench(!reportId);
        if (reportId && app.report?.id !== reportId) {
            openReport(reportId, false).catch(error => notice(error.message, true));
        }
    }
    if (view === "match") loadLobby().catch(error => notice(error.message, true));
    if (view === "game") {
        enterGame(rest[0] ? decodeURIComponent(rest[0]) : "").catch(error => notice(error.message, true));
    }
    if (view === "records") {
        const recordId = rest[0] ? decodeURIComponent(rest[0]) : "";
        if (recordId) {
            if (app.recordsDetail?.id !== recordId) {
                openRecord(recordId, false).catch(error => {
                    notice(error.message, true);
                    location.hash = "#records";
                });
            }
        } else if (app.recordsDetail) {
            closeRecord(false);
        }
        loadRecords().catch(error => notice(error.message, true));
    }
    if (view === "settings") showSettingsTab(rest[0] || "models", false);
    if (view === "courses" || view === "course" || view === "learn") courseRoute(route);
    if (app.pendingNotice) {
        notice(app.pendingNotice, true);
        app.pendingNotice = "";
    } else {
        notice();
    }
    // 建库内部的步骤跳转 (选级别/题型、返回) 不回页顶: 目录在很长的已选题目
    // 面板下方, 回顶后每步都要重新滚回目录; 改为把目录区滚入视口。
    // 首次进入建库、跨视图切换与其余同视图跳转保持原有回顶行为。
    if (build && view === previousView && !enteredBuild) {
        const catalog = $("builder-catalog");
        if (catalog && !catalog.hidden) catalog.scrollIntoView({block: "start"});
    } else {
        window.scrollTo(0, 0);
    }
}

$("match-size").onchange = renderMatch;
const focusSetup = () => {
    $("match-form").closest(".setup").scrollIntoView({block: "start"});
    $("player-b-toggle").focus({preventScroll: true});
};
$("match-refresh").onclick = () => loadLobby().catch(error => notice(error.message, true));
$("match-comment-jump").onclick = () => {
    if (app.match?.id) {
        location.hash = "#match/" + encodeURIComponent(app.match.id);
        setTimeout(() => {
            const panel = $("match-comment-panel");
            if (panel) panel.scrollIntoView({block: "start"});
            $("match-comment-generate")?.focus({preventScroll: true});
        }, 120);
    } else {
        notice("还没进入任何对局：先在列表打开一盘，或用右侧表单新建一盘，进入对局后就能在右侧面板生成局面解说。", true);
    }
};
$("match-new").onclick = () => { location.hash = "#match"; focusSetup(); };
$("match-rename").onclick = async () => {
    const match = app.match;
    if (!match) return;
    const title = window.prompt("对局名称", match.title || "");
    if (title == null) return;
    await api(gamePath(match.id) + "/rename", {title});
    notice("已改名");
    await refreshOverview();
    await openMatch(match.id);
};
$("match-remove").onclick = event => {
    const match = app.match;
    const button = event.currentTarget;
    if (!match) return;
    armDelete(button, async () => {
        await api(gamePath(match.id) + "/remove", {});
        const title = match.title;
        app.match = null;
        localStorage.removeItem("go-studio-match");
        renderMatch();
        await refreshOverview();
        // 删除已离开的对局后回到列表, 不停留在已删对局的幽灵空棋盘上。
        location.hash = "#match";
        notice("已删除 " + title + "，已返回对局列表");
        setTimeout(() => notice("已删除 " + title + "，已返回对局列表"), 150);
    }, match.title || "这盘对局");
};
for (const button of all("[data-preset]")) {
    button.onclick = () => {
        const preset = button.dataset.preset;
        for (const item of all("[data-preset]")) item.setAttribute("aria-pressed", String(item === button));
        $("player-b").value = preset === "human" ? "human" : "model";
        $("player-w").value = preset === "llm" ? "model" : "katago";
        renderPlayerSelects();
    };
}
for (const id of ["player-b", "player-w"]) {
    $(id).onchange = () => all("[data-preset]").forEach(button => button.setAttribute("aria-pressed", "false"));
}
$("match-form").onsubmit = event => {
    event.preventDefault();
    const fields = Object.fromEntries(new FormData(event.target));
    const engine = ["b", "w"].find(color => fields[color] === "katago");
    busy(event.submitter, async () => {
        const match = await api("/matches", {...fields, size: Number(fields.size),
            models: {b: playerConfig("b"), w: playerConfig("w")},
            visits: engine ? app.playerVisits[engine] : 100,
            color_assignment: app.colorMode || "fixed",
            nigiri_guess: $("nigiri-guess").value});
        ++app.matchRequest;
        app.match = match;
        localStorage.setItem("go-studio-match", match.id);
        renderMatch();
        location.hash = "#match/" + encodeURIComponent(match.id);
        await refreshOverview();
    });
};

for (const button of all("[data-color-mode]")) {
    button.onclick = () => {
        app.colorMode = button.dataset.colorMode;
        for (const item of all("[data-color-mode]")) {
            item.setAttribute("aria-pressed", String(item === button));
        }
        $("nigiri-options").hidden = app.colorMode !== "nigiri";
        $("player-b-label").textContent = app.colorMode === "nigiri" ? "棋手 A" : "黑方";
        $("player-w-label").textContent = app.colorMode === "nigiri" ? "棋手 B" : "白方";
    };
}
$("pass").onclick = () => play("pass");
connectButton("ownership-toggle", toggleOwnership);
connectButton("score-open", openScore);
$("resign-open").onclick = () => {
    const terminate = $("resign-open").dataset.mode === "terminate";
    $("resign-choice").hidden = terminate;
    $("terminate-choice").hidden = !terminate;
};
$("resign-cancel").onclick = () => {
    $("resign-choice").hidden = true;
};
$("terminate-cancel").onclick = () => {
    $("terminate-choice").hidden = true;
};
connectButton("resign-b", () => resignMatch("b"));
connectButton("resign-w", () => resignMatch("w"));
connectButton("terminate-confirm", terminateMatch);
connectButton("score-reset", openScore);
$("score-apply").onclick = () => {
    const button = $("score-apply");
    busy(button, () => applyScore(button));
};
$("records-refresh").onclick = () => busy($("records-refresh"), loadRecords);

async function openAccounts() {
    const data = await api("/platform-accounts");
    const list = $("accounts-list");
    $("accounts-error").hidden = true;
    if (!data.total) {
        list.replaceChildren(node("p", "还没有读到平台账号。上传野狐 / 弈城 / 星阵的 SGF 后，这里会自动列出棋谱里出现过的账号。", "empty"));
    } else {
        const groups = data.platforms.map(group => {
            const box = node("section", null, "accounts-group");
            box.append(node("h3", group.name + "（" + group.accounts.length + "）"));
            for (const account of group.accounts) {
                const row = node("label", null, "accounts-row");
                const input = document.createElement("input");
                input.type = "checkbox";
                input.checked = Boolean(account.mine);
                input.dataset.platform = group.name;
                input.dataset.account = account.id;
                const who = account.colors.map(color => color === "b" ? "黑" : "白").join("/");
                row.append(input, node("strong", account.id),
                    node("span", account.records + " 盘 · " + who, "muted"));
                box.append(row);
            }
            return box;
        });
        list.replaceChildren(...groups);
    }
    $("accounts-dialog").showModal();
}

$("records-accounts").onclick = () => busy($("records-accounts"), openAccounts);
$("accounts-save").onclick = () => busy($("accounts-save"), async () => {
    const picked = [...$("accounts-list").querySelectorAll("input[type=checkbox]")]
        .filter(input => input.checked)
        .map(input => ({platform: input.dataset.platform, id: input.dataset.account}));
    try {
        const result = await api("/platform-accounts", {items: picked, mine: true});
        $("accounts-dialog").close();
        notice("已认领 " + result.claimed + " 盘对局");
        await loadRecords();
        await refreshOverview();
    } catch (error) {
        $("accounts-error").hidden = false;
        $("accounts-error").textContent = error.message;
    }
});
$("records-upload").onclick = () => $("records-file").click();
$("records-file").onchange = event => {
    const file = event.target.files[0];
    event.target.value = "";
    if (file) busy($("records-upload"), () => uploadRecord(file));
};
connectButton("records-analyze", () => startRecordsJob(null));
connectButton("records-reanalyze", () => startRecordsJob([app.recordsDetail.id]));
const recordsPly = () => app.recordsView.state?.move_number || 0;
const recordsTotal = () => app.recordsView.latest?.move_number || 0;

// 目标手数只保留最新的一个: 连点/长按/拖动都合并成一次请求, 不会堆积。
function recordsSeek(target) {
    const total = recordsTotal();
    if (!total) return;
    app.recordsSeek = Math.min(total, Math.max(0, target));
    if (app.recordsSeeking) return;
    app.recordsSeeking = true;
    (async () => {
        try {
            while (app.recordsSeek != null && app.recordsSeek !== recordsPly()) {
                const next = app.recordsSeek;
                app.recordsSeek = null;
                await recordsGo(next);
            }
        } catch (error) {
            notice(error.message, true);
        } finally {
            app.recordsSeeking = false;
            app.recordsSeek = null;
        }
    })();
}

$("records-back10").onclick = () => recordsSeek(recordsPly() - 5);
$("records-prev").onclick = () => recordsSeek(recordsPly() - 1);
$("records-next").onclick = () => recordsSeek(recordsPly() + 1);
$("records-fwd10").onclick = () => recordsSeek(recordsPly() + 5);
$("records-first").onclick = () => recordsSeek(0);
$("records-end").onclick = () => recordsSeek(recordsTotal());
$("records-scrub").oninput = event => {
    $("records-ply").textContent = "第 " + event.target.value + "/" + recordsTotal() + " 手";
    recordsSeek(Number(event.target.value));
};
$("records-chart").onclick = event => {
    const canvas = event.currentTarget;
    const curve = app.recordsDetail?.review?.curve || [];
    if (curve.length < 2) return;
    const rect = canvas.getBoundingClientRect();
    const offset = (event.clientX - rect.left) / rect.width * canvas.width;
    const left = 44;
    const right = canvas.width - 44;
    const ratio = Math.min(1, Math.max(0, (offset - left) / (right - left)));
    recordsSeek(Math.round(ratio * (curve.length - 1)));
};
$("records-trial-toggle").onclick = () => toggleRecordsTrial();
$("records-trial-undo").onclick = () => undoRecordsTrial().catch(error => notice(error.message, true));
$("records-ownership-toggle").onclick = () => toggleRecordsOwnership().catch(error => notice(error.message, true));
connectButton("records-comment-generate", () => recordsCommentPanel.generate());
$("records-comment-engine").onchange = () => {
    recordsCommentPanel.reset();
    recordsCommentPanel.sync();
};
connectButton("match-comment-generate", () => matchCommentPanel.generate());
$("match-comment-engine").onchange = () => {
    matchCommentPanel.reset();
    matchCommentPanel.sync();
};
connectButton("records-ask-record", async () => {
    const row = app.recordsDetail;
    // 等新会话绑定完再写入棋谱，以免覆盖原会话的草稿。
    app.coach.pendingRecord = {id: row.id, title: row.title || row.id};
    location.hash = "#coach/thread/new";
});
// 工作区表单提交由 coach.js 的 coachBind 接管 (流式 Thread/Run/Task); 旧同步
// sendCoach 已移除, 这里不再绑第二套 submit, 避免双提交 (§6.1/MC-12)。
const wsNarrow = window.matchMedia("(max-width: 960px)");
const wsFold = () => { document.querySelector(".ws-learning").open = !wsNarrow.matches; };
wsFold();
wsNarrow.addEventListener("change", wsFold);
$("ws-detach").onclick = () => {
    $("ws-attach").value = "";
    $("ws-attach").onchange();
};
$("ws-prompts").onclick = event => {
    const prompt = event.target.closest("[data-prompt]");
    if (!prompt) return;
    const input = $("ws-coach-question");
    input.setRangeText(prompt.dataset.prompt, input.selectionStart, input.selectionEnd, "end");
    input.focus();
};
$("ws-coach-question").onkeydown = event => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
        event.preventDefault();
        if (!event.repeat && !$("ws-coach-send").disabled) $("ws-coach-form").requestSubmit();
    }
};
// 习题教练输入框同样 Enter 发送 (Shift+Enter 换行); 提问建议只填入输入框, 由用户点发送。
$("practice-coach-question").onkeydown = event => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
        event.preventDefault();
        if (!event.repeat && !$("practice-coach-send").disabled) $("practice-coach-form").requestSubmit();
    }
};
$("practice-agent-panel").addEventListener("click", event => {
    const prompt = event.target.closest(".practice-prompt");
    if (!prompt) return;
    const input = $("practice-coach-question");
    if (prompt.dataset.promptKind === "selected") {
        input.value = app.selection
            ? "我现在选的 " + app.selection + " 这个点下在这里有什么问题？请结合当前棋盘的气和棋块说明。"
            : "我还没选点。请先告诉我该观察哪些棋块和气，再一步步提示我往哪想。";
    } else {
        input.value = "请看着当前棋盘给我一个提示：该从哪块棋的气入手想？不要直接公布答案。";
    }
    input.focus();
});
document.addEventListener("click", event => {
    if (!event.target.closest("#ws-options summary")) $("ws-options").open = false;
});
$("ws-options").onkeydown = event => {
    if (event.key === "Escape") $("ws-options").open = false;
};
connectButton("coach-new", newCoachTopic);
connectButton("ws-back", async () => {
    saveWsAttachState();
    const target = app.coach.mode === "history" ? "#coach" : app.coach.returnHash || "#coach";
    app.coach.returnHash = "";
    if (location.hash === target) {
        await loadCoach(target.includes("history") ? {mode: "history"} : {mode: "list"});
    } else {
        location.hash = target;
    }
});
connectButton("ws-load-more", async () => {
    await refreshWsHistory(false);
});
{
    let searchTimer = null;
    $("ws-search").oninput = () => {
        clearTimeout(searchTimer);
        searchTimer = setTimeout(() => {
            refreshWsHistory(true).catch(error => notice(error.message, true));
        }, 250);
    };
    $("ws-history-filter").onchange = () => {
        refreshWsHistory(true).catch(error => notice(error.message, true));
    };
}
connectButton("ws-archive", async () => {
    const panel = typeof coachPanel !== "undefined" ? coachPanel : null;
    if (!panel?.thread?.thread_id) return;
    const threadId = panel.thread.thread_id;
    const archived = (panel.thread.status || "active") === "archived";
    try {
        const packet = await api("/coach/threads/" + encodeURIComponent(threadId) +
            (archived ? "/restore" : "/archive"), {});
        if (panel.thread?.thread_id !== threadId) return;
        panel.thread = packet.thread;
        panel.sessionKey = threadId;
        notice(archived ? "已恢复这条会话。" : "已归档这条会话，学习记录保持不变。");
        app.coach.returnHash = "";
        location.hash = "#coach";
    } catch (error) {
        notice(error.message, true);
    }
});
connectButton("ws-rename", async () => {
    const panel = typeof coachPanel !== "undefined" ? coachPanel : null;
    if (!panel?.thread?.thread_id) return;
    const titleEl = $("coach-title");
    const threadId = panel.thread.thread_id;
    const current = panel.thread.display_title || panel.thread.title || "";
    const input = node("input", null, "coach-title-input");
    input.maxLength = 80;
    input.value = current;
    input.setAttribute("aria-label", "会话标题");
    titleEl.after(input);
    titleEl.hidden = true;
    input.focus();
    input.select();
    let done = false;
    const commit = async save => {
        if (done) return;
        done = true;
        const value = input.value.trim();
        input.remove();
        titleEl.hidden = false;
        if (save && value && value !== current) {
            try {
                const packet = await api("/coach/threads/" +
                    encodeURIComponent(threadId) + "/rename", {title: value});
                if (panel.thread?.thread_id !== threadId) return;
                panel.thread = packet.thread;
                panel.sessionKey = panel.thread.thread_id;
                notice("标题已更新。");
            } catch (error) {
                notice(error.message, true);
            }
        }
        renderCoachTitle();
        refreshWsRecent().catch(() => {});
        if (app.coach.mode === "history") refreshWsHistory(true).catch(() => {});
    };
    input.onkeydown = event => {
        if (event.key === "Enter") commit(true);
        if (event.key === "Escape") commit(false);
    };
    input.onblur = () => commit(true);
});
connectButton("memory-daily-save", async () => {
    const minutes = Number($("memory-daily").value || 0);
    if (!(minutes >= 1 && minutes <= 240)) throw new Error("请填写 1 到 240 之间的分钟数");
    await api("/coach/memories", {
        key: "daily_minutes", kind: "preference", value: {minutes}, source: "user"});
    notice("已记住: 以后默认每天约 " + minutes + " 分钟。");
    renderMemories();
});
for (const id of ["records-platform", "records-color", "records-account", "records-search"]) {
    $(id).oninput = () => loadRecords().catch(error => notice(error.message, true));
}
for (const button of all("[data-records-scope]")) {
    button.onclick = () => {
        app.recordsScope = button.dataset.recordsScope;
        for (const item of all("[data-records-scope]")) {
            item.setAttribute("aria-pressed", String(item === button));
        }
        loadRecords().catch(error => notice(error.message, true));
    };
}
for (const button of all("[data-records-analyzed]")) {
    button.onclick = () => {
        app.recordsAnalyzed = button.dataset.recordsAnalyzed;
        for (const item of all("[data-records-analyzed]")) {
            item.setAttribute("aria-pressed", String(item === button));
        }
        loadRecords().catch(error => notice(error.message, true));
    };
}
$("records-back").onclick = event => {
    event.preventDefault();
    closeRecord();
};
// 复盘习惯用键盘: ←/→ 逐手, Home/End 跳到开局/终局。
document.addEventListener("keydown", event => {
    if (app.view !== "records" || !app.recordsDetail || !app.recordsView?.latest) return;
    if (event.metaKey || event.ctrlKey || event.altKey) return;
    if (event.target.closest("input, textarea, select, dialog")) return;
    const state = app.recordsView.state;
    const ply = state?.move_number || 0;
    const last = app.recordsView.latest.move_number || 0;
    let target = null;
    const step = event.shiftKey ? 5 : 1;
    if (event.key === "ArrowLeft") target = ply - step;
    else if (event.key === "ArrowRight") target = ply + step;
    else if (event.key === "Home") target = 0;
    else if (event.key === "End") target = last;
    if (target === null || target < 0 || target > last) return;
    event.preventDefault();
    recordsSeek(target);
});
connectButton("auto-start", async () => {
    const id = app.match.id;
    await api(gameRoute(id) + "/automation", {action: "run", limit: Number($("steps").value)});
    await openMatch(id);
});
connectButton("auto-pause", async () => {
    await api(gameRoute(app.match.id) + "/automation", {action: "pause"});
    await openMatch(app.match.id);
});
connectButton("retry-engine", async () => {
    await api(gameRoute(app.match.id) + "/retry", {});
    await openMatch(app.match.id);
});
connectButton("harness-open", async () => {
    const instructions = await api("/harness/" + encodeURIComponent(app.match.id));
    const target = $("harness-commands");
    target.replaceChildren();
    for (const [color, commands] of Object.entries(instructions)) {
        target.append(node("h3", colors[color] + "方棋手"));
        for (const [key, label] of [["observe", "观察"], ["wait", "等待轮到本方"], ["move", "落子"]]) {
            const row = node("div");
            const text = node("textarea", null, "command");
            text.readOnly = true;
            text.value = commands[key];
            text.setAttribute("aria-label", colors[color] + "方" + label + "指令");
            const copy = node("button", "复制", "button secondary compact");
            copy.type = "button";
            copy.onclick = async () => {
                try {
                    await navigator.clipboard.writeText(text.value);
                    copy.textContent = "已复制";
                } catch {
                    text.focus();
                    text.select();
                    copy.textContent = "已选中，按 Ctrl+C 复制";
                }
            };
            row.append(node("strong", label), text, copy);
            target.append(row);
        }
    }
    $("harness-dialog").showModal();
});
connectButton("catalog-refresh", async () => {
    app.unitCache.clear();
    app.unitSetCache.clear();
    app.practiceUnits = [];
    app.builderUnits = [];
    app.selectedQuestions.clear();
    app.builderSelection.clear();
    app.builderCategories.clear();
    app.practiceUnit = null;
    app.exercises = [];
    app.question = null;
    app.selection = null;
    app.solution = null;
    setOverview(await api("/catalog", {}));
    renderQuestion();
    renderBench();
});

connectButton("next-question", () => stepExercise(1));
connectButton("prev-question", () => stepExercise(-1));
connectButton("show-answer", showAnswer);
connectButton("answer", submitAnswer);
connectButton("solution-back", () => showSolution(app.solution.parent));
connectButton("bench-start", runBench);
connectButton("bench-parallel-start", runBenchParallel);
$("bench-parallel-add").onclick = addBenchParallelModel;
connectButton("report-rerun", () => runBench(app.report.id));
bindModelTriggers();
$("benchmark-select").onchange = () => {
    localStorage.setItem("go-studio-benchmark", $("benchmark-select").value);
    renderBenchmarkSelection();
    syncButtons();
};
$("benchmark-create").onclick = openBenchmarkBuilder;
$("builder-all-unit").onclick = () => selectBuilderUnit(true);
$("builder-none-unit").onclick = () => selectBuilderUnit(false);
$("builder-all-level").onclick = () => busy($("builder-all-level"), () => selectBuilderLevel(true));
$("builder-none-level").onclick = () => busy($("builder-none-level"), () => selectBuilderLevel(false));
$("benchmark-import").onclick = () => $("benchmark-file").click();
$("benchmark-file").onchange = event => {
    const file = event.target.files[0];
    if (file) busy($("benchmark-import"), () => importBenchmark(file));
    event.target.value = "";
};
connectButton("benchmark-export", async () => {
    const packet = await api("/benchmarks/" + encodeURIComponent($("benchmark-select").value));
    fileDownload(packet.name + "-" + packet.version + ".json", packet);
});
$("builder-clear").onclick = clearBuilderSelection;
$("benchmark-edit").onclick = () => busy($("benchmark-edit"), openBenchmarkEditor);
$("benchmark-form").onsubmit = event => {
    event.preventDefault();
    busy(event.submitter, async () => {
        try {
            const categories = {};
            for (const item of app.builderSelection.values()) {
                categories[item.id] = (app.builderCategories.get(item.id) || "").trim() || item.topic;
            }
            const saved = await api("/benchmarks", {name: $("benchmark-name").value,
                description: $("benchmark-note").value, ids: [...app.selectedQuestions],
                categories});
            localStorage.setItem("go-studio-benchmark", saved.id);
            await refreshOverview();
            location.hash = "#bench";
            notice("已保存 " + saved.name + " · 版本 " + saved.version);
        } catch (error) {
            $("builder-error").hidden = false;
            $("builder-error").textContent = error.message;
        }
    });
};
connectButton("bench-questions", exportQuestions);
$("bench-import").onclick = () => $("bench-file").click();
$("bench-file").onchange = event => {
    const file = event.target.files[0];
    if (file) busy($("bench-import"), () => importAnswers(file));
    event.target.value = "";
};
$("report-export").onclick = () => fileDownload("go-bench-" + app.report.id + ".json", app.report);
$("report-delete").onclick = () => {
    if (app.report) armDelete($("report-delete"), () => deleteReport(app.report.id),
        app.report.model + " 的测评报告");
};
connectButton("coach-generate", async () => {
    const plan = await api("/coach", {days: Number($("coach-days").value)});
    app.overview.training.plan = plan;
    renderTraining(app.overview.training);
});
for (const button of all("[data-settings-tab]")) {
    button.onclick = () => showSettingsTab(button.dataset.settingsTab);
}
$("pref-size").onchange = () => {
    localStorage.setItem("go-studio-size", $("pref-size").value);
    $("match-size").value = $("pref-size").value;
    renderMatch();
};
$("pref-days").onchange = () => {
    localStorage.setItem("go-studio-days", $("pref-days").value);
    $("coach-days").value = $("pref-days").value;
};
$("pref-identity").onchange = async () => {
    const identity = $("pref-identity").value.trim();
    const data = await api("/preferences", {identity});
    app.overview = {...app.overview, identity: data.identity};
    notice(identity ? "已设置棋手名：" + identity : "已清除棋手名");
    await loadRecords();
};
$("pref-knowledge-graph").onchange = async () => {
    const enabled = $("pref-knowledge-graph").checked;
    const data = await api("/preferences", {knowledge_graph_enabled: enabled});
    app.overview = {...app.overview, knowledge_graph_enabled: Boolean(data.knowledge_graph_enabled)};
    notice(enabled ? "已启用围棋知识图谱：教练可查询术语、手法机制与例局" : "已关闭围棋知识图谱");
};
async function saveContextSettings(values) {
    const data = await api("/preferences", {context_settings: values});
    app.overview = {...app.overview, context_settings: data.context_settings};
    renderContextSettings(data.context_settings);
    return data.context_settings;
}
connectButton("context-settings-save", async () => {
    const saved = await saveContextSettings(collectContextSettings());
    $("context-settings-note").textContent = "已保存，下一轮请求起生效。";
    notice("上下文设置已保存");
    return saved;
});
connectButton("context-settings-reset", async () => {
    const defaults = Object.fromEntries(CONTEXT_SETTING_FIELDS.map(field => [field.key, field.fallback]));
    await saveContextSettings(defaults);
    $("context-settings-note").textContent = "已恢复默认值，下一轮请求起生效。";
    notice("上下文设置已恢复默认值");
});
$("provider-add").onclick = () => openProvider(null);
$("provider-cancel").onclick = () => $("provider-dialog").close();
$("provider-filter").oninput = renderProviderModels;
$("provider-kind").onchange = () => {
    const draft = app.providerDraft;
    const kind = app.overview?.provider_kinds?.[$("provider-kind").value];
    const known = Object.values(app.overview?.provider_kinds || {}).map(info => info.base_url);
    const current = $("provider-base").value.trim().replace(/\/+$/, "");
    if (!current || known.includes(current)) $("provider-base").value = kind?.base_url || "";
    draft.catalog = [...(kind?.catalog || [])];
    draft.models = draft.catalog.map(row => row.id);
    draft.added = [];
    renderProviderModels();
};
$("provider-all").onclick = () => {
    const draft = app.providerDraft;
    const chosen = new Set([...draft.models, ...visibleProviderModels().map(row => row.id)]);
    draft.models = draft.catalog.filter(row => chosen.has(row.id)).map(row => row.id);
    renderProviderModels();
};
$("provider-none").onclick = () => {
    const draft = app.providerDraft;
    const hidden = new Set(visibleProviderModels().map(row => row.id));
    draft.models = draft.models.filter(id => !hidden.has(id));
    renderProviderModels();
};
$("provider-manual-add").onclick = () => {
    const id = $("provider-manual").value.trim();
    if (!id) return;
    const draft = app.providerDraft;
    if (!draft.catalog.some(row => row.id === id)) {
        draft.catalog.push({id, name: id});
        draft.added.push(id);
    }
    if (!draft.models.includes(id)) draft.models = [...draft.models, id];
    $("provider-manual").value = "";
    renderProviderModels();
};
/* 刷新模型列表只拉取预览: 用弹窗里的草稿字段 (含未保存的 key/地址) 请求,
 * 不先落盘保存提供商; 刷新失败时已保存的配置不会被覆写, 点「保存」后才生效。 */
$("engine-recheck").onclick = () => busy($("engine-recheck"), async () => {
    await refreshOverview();
    notice(app.overview?.katago ?
        "KataGo 已可用，可在人机对局和复盘中调用。" :
        "KataGo 仍未启用：请按下方步骤改好 llmboard.json 后重启本地服务，再回来重新检查。");
});

$("provider-refresh").onclick = () => busy($("provider-refresh"), async () => {
    const draft = app.providerDraft;
    try {
        const key = $("provider-key").value.trim();
        const body = {name: $("provider-name").value, kind: $("provider-kind").value,
            base_url: $("provider-base").value};
        if (draft.id) body.id = draft.id;
        if (key) body.key = key;
        else if (draft.clearKey) body.clear_key = true;
        const data = await api("/providers/models", body);
        draft.catalog = [...(data.catalog || [])];
        const known = new Set(draft.catalog.map(row => row.id));
        draft.models = draft.models.filter(id => known.has(id));
        draft.added = [];
        renderProviderModels();
        notice("已获取 " + draft.catalog.length + " 个模型（仅预览，点「保存」后生效）");
    } catch (error) {
        providerError(error.message + "（本次刷新未保存任何配置）");
    }
});
const providerKeyClear = $("provider-key-clear");
if (providerKeyClear) providerKeyClear.onchange = () => {
    app.providerDraft.clearKey = providerKeyClear.checked;
    $("provider-key").placeholder = providerKeyClear.checked
        ? "将清除已保存的 key（点保存后生效）" : "留空则保持已保存的 key";
};
$("provider-form").onsubmit = event => {
    event.preventDefault();
    busy($("provider-save"), async () => {
        try {
            const saved = await submitProvider();
            $("provider-dialog").close();
            notice("已保存 " + (saved?.name || "模型提供商"));
        } catch (error) {
            providerError(error.message);
        }
    });
};
$("courses-refresh").onclick = () => loadCourses().catch(error => notice(error.message, true));
$("gen-start").onclick = () => busy($("gen-start"), startGeneration)
    .catch(error => notice(error.message, true));
$("course-start").onclick = () => {
    const state = app.course || {};
    const courseId = state.course ? state.course.course_id : "";
    if (courseId) startCourse(courseId, app.course.course.status === "demo", state.version).catch(error => notice(error.message, true));
};
$("slide-prev").onclick = () => {
    const slides = courseSlides();
    const state = app.course || {};
    const index = slides.findIndex(slide => slide.slide_id === state.slideId);
    if (index > 0) gotoSlide(slides[index - 1].slide_id);
};
$("slide-next").onclick = () => {
    const slides = courseSlides();
    const state = app.course || {};
    const index = slides.findIndex(slide => slide.slide_id === state.slideId);
    if (index >= 0 && index < slides.length - 1) gotoSlide(slides[index + 1].slide_id);
};
$("slide-replay").onclick = () => replaySlide().catch(error => notice(error.message, true));
$("slide-hint").onclick = () => requestHint().catch(error => notice(error.message, true));
$("slide-submit").onclick = () => submitSlide().catch(error => notice(error.message, true));
$("slide-answer-input").oninput = event => {
    if (app.course) app.course.answer = event.target.value;
};
$("slide-answer-input").addEventListener("keydown", event => {
    // 输入框回车 = 提交 (键盘等价入口); 数量/选项作答也走同一提交。
    if (event.key === "Enter") {
        event.preventDefault();
        submitSlide().catch(error => notice(error.message, true));
    }
});

window.addEventListener("hashchange", showView);

async function initialize() {
    renderMatch();
    renderQuestion();
    loadPreferences();
    showSettingsTab(sessionStorage.getItem("go-studio-settings-tab") || "models", false);
    showView();
    try {
        const ids = JSON.parse(sessionStorage.getItem("go-studio-export") || "[]");
        app.exportIds = Array.isArray(ids) ? ids : [];
        app.exportedBenchmark = sessionStorage.getItem("go-studio-export-benchmark");
        await refreshOverview();
        const stored = localStorage.getItem("go-studio-match");
        const candidates = app.overview.matches.filter(match => !match.game_over);
        const target = candidates.find(match => match.id === stored) || candidates[0];
        if (target) {
            await openMatch(target.id);
        } else if (stored) {
            localStorage.removeItem("go-studio-match");
        }
        app.job = sessionStorage.getItem("go-studio-job");
        try {
            const savedJobs = JSON.parse(sessionStorage.getItem("go-studio-bench-jobs") || "[]");
            app.benchJobs = Array.isArray(savedJobs) ? savedJobs : [];
        } catch {
            app.benchJobs = [];
        }
        if (app.job || app.benchJobs.length) {
            showBenchProgress("测评运行中，完成后会显示逐题评分。");
            pollBench();
        }
    } catch (error) {
        notice(error.message, true);
    }
    syncButtons();
}

let matchPolling = false;
setInterval(async () => {
    if (matchPolling || !app.match || app.view !== "game" || app.matchBusy || document.hidden) return;
    matchPolling = true;
    const current = app.match.id;
    const revision = app.matchRequest;
    const ended = Boolean(app.match.state.game_over);
    try {
        const match = await api(gameRoute(current));
        if (revision === app.matchRequest && app.match?.id === current && !app.matchBusy) {
            app.match = match;
            renderMatch();
            // 刚结束这一手: 让「最近对局」和对局列表同步成已结束, 不必等下一次进入页面。
            if (!ended && match.state.game_over) refreshOverview().catch(() => {});
        }
    } catch {
        if (revision === app.matchRequest && app.match?.id === current) {
            $("match-status").textContent = "正在重新连接对局…";
        }
    } finally {
        matchPolling = false;
    }
}, 1250);

// 延后一拍: coach.js / course.js 是 defer 脚本, 要等它们执行完才有课程路由。
setTimeout(initialize, 0);
