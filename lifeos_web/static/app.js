"use strict";

const app = document.querySelector("#app");
const drawer = document.querySelector("#detail-drawer");
const drawerTitle = drawer.querySelector("#drawer-title");
const drawerMeta = drawer.querySelector(".detail-meta");
const drawerBody = drawer.querySelector(".drawer-body");
const drawerScrim = document.querySelector("#drawer-scrim");
const toast = document.querySelector("#toast");
const companyTimeDrawer = document.querySelector("#company-time-drawer");
const companyTimeTrigger = document.querySelector("#company-time-trigger");
const companyTimePane = document.querySelector("#company-time-pane");
const companyTimeNext = document.querySelector("#company-time-next");

const state = {
  snapshot: null,
  tab: "work",
  board: "tasks",
  workMode: "doing",
  requestMode: "推进中",
  foldedRequests: new Set(),
  progress: null,
  expanded: new Set(),
  expandedFor: null,
  noteMode: "open",
  insightMode: "active",
  reportDay: null,
  report: null,
  calendarMonth: null,
  companyTimeMonth: null,
};
const narrowScreen = window.matchMedia("(max-width: 760px)");
let focusBeforeDrawer = null;
let reportRequest = 0;
let snapshotRequest = null;
let lastSnapshotAt = 0;
let lastSnapshotKey = "";
let pendingSnapshotRender = false;

const TABS = ["work", "notes", "insights", "daily"];

const labels = {
  draft: "草稿",
  recorded: "已记录",
  confirmed: "已确认",
};

const kindLabels = { task: "待办", note: "随记", question: "疑问", insight: "洞见", progress: "推进" };
const beijingDate = new Intl.DateTimeFormat("sv-SE", { timeZone: "Asia/Shanghai", dateStyle: "short" });

function workDate() {
  return state.snapshot.published ? beijingDate.format(new Date()) : state.snapshot.reference_date;
}

function esc(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function text(value, fallback = "—") {
  return value === null || value === undefined || value === "" ? fallback : esc(value);
}

function stateClass(value) {
  if (["open", "recorded", "confirmed"].includes(value)) return "is-blue";
  if (value === "draft") return "is-amber";
  return "";
}

function status(value) {
  return `<span class="state-label ${stateClass(value)}">${esc(labels[value] || value || "未知")}</span>`;
}

function showToast(message) {
  toast.textContent = message;
  toast.classList.add("is-visible");
  window.clearTimeout(showToast.timer);
  showToast.timer = window.setTimeout(() => toast.classList.remove("is-visible"), 2200);
}

function setTab(tab) {
  state.tab = tab;
  document.querySelectorAll("[data-tab]").forEach((element) => {
    element.classList.toggle("is-active", element.dataset.tab === tab && element.classList.contains("tab"));
    if (element.classList.contains("tab")) {
      if (element.dataset.tab === tab) element.setAttribute("aria-current", "page");
      else element.removeAttribute("aria-current");
    }
  });
  window.location.hash = tab;
  closeDrawer();
  render();
}

function dataSelector(element) {
  return [...element.attributes].filter(({ name }) => name.startsWith("data-"))
    .map(({ name, value }) => `[${name}="${CSS.escape(value)}"]`).join("");
}

// 顶栏和筛选行固定，内容在带 data-scroll 的区域里滚。重画时同一份内容停在原处、焦点不丢，换了内容就从头看。
function show(html) {
  const focused = app.contains(document.activeElement) ? dataSelector(document.activeElement) : "";
  const offsets = new Map([...app.querySelectorAll("[data-scroll]")].map((area) => [area.dataset.scroll, area.scrollTop]));
  app.innerHTML = html;
  app.querySelectorAll("[data-scroll]").forEach((area) => { area.scrollTop = offsets.get(area.dataset.scroll) ?? 0; });
  if (focused) app.querySelector(focused)?.focus({ preventScroll: true });
}

// 分组卡片整列一起滚。
function viewBody(key, body) {
  return `<section class="view-body" data-scroll="${esc(key)}">${body}</section>`;
}

// 单张清单：白卡占满剩余高度，行在卡片里滚。
function listPanel(key, lines, className = "") {
  return `<section class="entry-lines list-panel ${className}" data-scroll="${esc(key)}">${lines.join("")}</section>`;
}

function viewHeading(label, count, controls = "") {
  return `<header class="view-heading">
    ${controls}
    ${label ? `<p class="view-count">${esc(label)}<b>${count}</b></p>` : ""}
  </header>`;
}

function segmented(name, active, options) {
  return `<div class="segmented" role="group" aria-label="${esc(name)}">
    ${options.map(([value, label, count]) => `<button class="${active === value ? "is-active" : ""}" data-mode-group="${esc(name)}" data-mode="${esc(value)}" aria-pressed="${active === value ? "true" : "false"}">${esc(label)}${count ? `<span class="segment-count">${count}</span>` : ""}</button>`).join("")}
  </div>`;
}

function emptyState(message) {
  return `<section class="empty-state"><div class="empty-mark">∿</div><p>${esc(message)}</p></section>`;
}

// 子弹笔记的记号：未开始是空心点，完成用对号，转成别的用 >。
const MARKS = {
  task: `<path class="is-filled" d="M8.3 5.5c1.5.1 2.6 1.3 2.4 2.7-.1 1.4-1.4 2.4-2.8 2.2-1.4-.1-2.4-1.3-2.2-2.7.1-1.3 1.3-2.3 2.6-2.2z"/>`,
  done: `<path d="M3.6 8.6c1.1.9 2 1.9 2.9 3 1.7-2.8 3.7-5.4 6.1-7.8"/>`,
  not_started: `<circle cx="8" cy="8" r="2.4"/>`,
  converted: `<path d="M5.1 4.2c1.9 1.4 3.8 2.6 5.8 3.9-1.9 1.3-3.9 2.6-5.8 3.9"/>`,
  note: `<path d="M4.1 8.4c2.6-.4 5.2-.1 7.8-.5"/>`,
  question: `<path d="M5.8 6c.1-1.5 1.2-2.4 2.5-2.3 1.3.1 2.3 1.1 2.1 2.4-.2 1-1 1.5-1.7 1.9-.6.4-.9.9-.9 1.7"/><path d="M7.8 12.3h.1"/>`,
  insight: `<path d="M8.2 3.2c-.2 2.1 0 4.2-.2 6.2"/><path d="M8 12.4h.1"/>`,
};
const ICONS = {
  star: `<path d="M8.1 1.8c.6 1.3 1.2 2.6 1.9 3.9 1.4.1 2.8.3 4.2.6-1 1-2.1 1.9-3.1 2.9.3 1.4.5 2.8.7 4.2L8 11.4c-1.3.7-2.5 1.3-3.8 2 .2-1.4.5-2.8.8-4.2-1-1-2-1.9-3-2.9 1.4-.2 2.8-.4 4.2-.5.6-1.4 1.2-2.7 1.9-4z"/>`,
  folder: `<path d="M2.4 4.6c0-.7.4-1.1 1.1-1.1h2.8c.5 0 .8.2 1.1.6l.6.9h4.6c.7 0 1.1.4 1.1 1.1v5.8c0 .7-.4 1.1-1.1 1.1H3.5c-.7 0-1.1-.4-1.1-1.1z"/>`,
  person: `<circle cx="8" cy="5.5" r="2.4"/><path d="M3.4 13c.5-2.3 2.2-3.6 4.6-3.6s4.1 1.3 4.6 3.6"/>`,
  chevron: `<path d="M5.2 6.3c1 1.1 1.9 2.2 2.9 3.3 1-1.1 1.9-2.2 2.9-3.2"/>`,
};
const CLOSED_LABELS = { done: "想通了", converted: "转成了", dropped: "划掉" };

function svg(body) {
  return `<svg viewBox="0 0 16 16" aria-hidden="true" focusable="false">${body}</svg>`;
}

function markName(entry) {
  if (entry.kind === "progress") return "task";
  if (entry.kind === "request") return { 推进中: "task", 已接: "not_started" }[entry.state] || "question";
  if (["done", "not_started", "converted"].includes(entry.status)) return entry.status;
  return entry.kind;
}

function bullet(entry) {
  return `<span class="bullet" title="${esc(entry.status_label || kindLabels[entry.kind])}">${svg(MARKS[markName(entry)])}</span>`;
}

function starMark(entry) {
  return entry.starred && entry.live ? `<span class="star-mark" title="重要">${svg(ICONS.star)}</span>` : "";
}

function monthDay(value, { chinese = false } = {}) {
  const [, month, day] = String(value).slice(0, 10).split("-").map(Number);
  if (!month || !day) return esc(value);
  return chinese ? `${month}月${day}日` : `${month}/${day}`;
}

// 截止只在有的时候写：普通的灰色日期，快到期的橙色写剩几天，过期的红色写逾期几天；前面的小圆点跟着变色。
function dueMark({ due: value, days_until_due: snapshotDays }, referenceDate, dateFormat) {
  if (!value) return "";
  const elapsed = (Date.parse(referenceDate) - Date.parse(state.snapshot.reference_date)) / 86400000;
  const days = snapshotDays - elapsed;
  const title = `截止 ${esc(value)}`;
  if (days < 0) return `<span class="due-mark is-overdue" title="${title}">逾期 ${-days} 天</span>`;
  if (days === 0) return `<span class="due-mark is-urgent" title="${title}">今天到期</span>`;
  if (days <= state.snapshot.urgent_window_days) return `<span class="due-mark is-urgent" title="${title}">${days} 天后</span>`;
  return `<span class="due-mark" title="${title}">${monthDay(value, dateFormat)}</span>`;
}

function ownerMark(owner) {
  return `<span class="owner-mark" title="负责人：${esc(owner)}">${svg(ICONS.person)}<span>${esc(owner)}</span></span>`;
}

function projectDay(project, day) {
  const name = project?.name ? `<span class="aside-project">${svg(ICONS.folder)}<span>${esc(project.name)}</span></span><span class="aside-divider"></span>` : "";
  return `${name}<span>${monthDay(day)}</span>`;
}

function tagMark(label) {
  return label ? `<span class="tag-mark">${esc(label)}</span>` : "";
}

function entryLine(entry, { aside = "", sub = "", tag = "" } = {}) {
  const owner = entry.kind === "task" ? entry.owner : null;
  const badge = owner ? ownerMark(owner) : "";
  const classes = ["entry-line", `is-${entry.kind}`];
  if (["done", "converted"].includes(entry.status)) classes.push("is-done");
  if (entry.status === "dropped") classes.push("is-dropped");
  if (owner && entry.live) classes.push("is-waiting");
  const detail = entry.warning || sub;
  return `<button class="${classes.join(" ")}" data-open-id="${esc(entry.id)}">
    ${bullet(entry)}
    <span class="entry-body"><span class="entry-text">${esc(entry.text)}</span>${starMark(entry)}${tag}${badge}${detail ? `<span class="entry-sub${entry.warning ? " is-warning" : ""}">${esc(detail)}</span>` : ""}</span>
    <span class="entry-aside">${aside}</span>
  </button>`;
}

function sheet(body) {
  return `<div class="entry-lines">${body}</div>`;
}

function foldCard(key, summary, open, lines, project = "") {
  const icon = project ? `<span class="work-head-icon">${svg(ICONS.folder)}</span>` : "";
  return `<article class="work-card${open ? "" : " is-folded"}">
    <button class="work-head fold-toggle" data-fold="${esc(key)}" aria-expanded="${open}">${icon}<h2 class="work-title">${esc(project || key)}</h2><span class="card-summary">${esc(summary)}</span><span class="fold-chevron">${svg(ICONS.chevron)}</span></button>
    ${open ? sheet(lines.join("")) : ""}
  </article>`;
}

function groupBy(items, keyOf) {
  const groups = new Map();
  items.forEach((item) => {
    const key = keyOf(item);
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(item);
  });
  return groups;
}

function momentValue(value) {
  const parsed = Date.parse(value || "");
  return Number.isNaN(parsed) ? 0 : parsed;
}

function byDue(left, right) {
  return (left.due ?? "9999").localeCompare(right.due ?? "9999") || (left.rank ?? 0) - (right.rank ?? 0);
}

function taskLines(tasks, referenceDate) {
  return tasks.sort(byDue).map((task) => entryLine(task, {
    tag: tagMark(task.project?.name),
    aside: dueMark(task, referenceDate),
    sub: task.status === "not_started" ? task.status_label : "",
  }));
}

// 已结束：完成和划掉放在一起，按了结的月份分组；默认只展开最近的一组。
function closedCards(tasks) {
  const closed = tasks.sort((left, right) => momentValue(right.updated_at) - momentValue(left.updated_at));
  const groups = groupBy(closed, (task) => {
    const [year, month] = String(task.updated_at).split("-");
    return `${year} 年 ${Number(month)} 月`;
  });
  // 跨月后回到默认：只展开最近的一组。
  const latest = groups.keys().next().value;
  if (latest !== state.expandedFor) {
    state.expanded = new Set(latest === undefined ? [] : [latest]);
    state.expandedFor = latest;
  }
  return [...groups.entries()].map(([key, members]) => {
    const done = members.filter((task) => task.status === "done").length;
    const dropped = members.length - done;
    return foldCard(key, `完成 ${done}${dropped ? ` · 划掉 ${dropped}` : ""}`, state.expanded.has(key), members.map((task) => entryLine(task, {
      tag: tagMark(task.project?.name),
      aside: `<span>${monthDay(task.updated_at)}</span>`,
      sub: task.status === "dropped" && task.note ? `划掉：${task.note}` : "",
    })));
  });
}

function isDoing(task, referenceDate) {
  return task.current_from ? task.current_from <= referenceDate : task.current;
}

function renderTasks(referenceDate) {
  const mode = state.workMode;
  const visible = state.snapshot.entries.filter((entry) => {
    if (entry.kind !== "task") return false;
    const current = isDoing(entry, referenceDate);
    if (mode === "doing") return current;
    if (mode === "later") return entry.live && !current;
    return !entry.live;
  });
  return {
    label: { doing: "在办", later: "以后", closed: "已结束" }[mode],
    count: visible.length,
    controls: segmented("work", mode, [["doing", "在办"], ["later", "以后"], ["closed", "已结束"]]),
    body: mode === "closed" ? closedCards(visible).join("") : "",
    lines: mode === "closed" ? null : taskLines(visible, referenceDate),
    empty: { doing: "现在没有在办的待办。", later: "没有留到以后的待办。", closed: "还没有结束的待办。" }[mode],
  };
}

// 需求：按状态切换，同一个项目放在一起，组内和组间都按完成日期排；有状态认不出来的才多一个「待核对」。
function renderRequests(referenceDate) {
  const stateOf = (request) => request.state || "待核对";
  const requests = [...state.snapshot.requests].sort(byDue);
  const modes = ["推进中", "已接", "待定"];
  if (requests.some((request) => !request.state)) modes.unshift("待核对");
  const mode = modes.includes(state.requestMode) ? state.requestMode : "推进中";
  const visible = requests.filter((request) => stateOf(request) === mode);
  const groups = groupBy(visible, (request) => request.project.key);
  return {
    label: mode,
    count: visible.length,
    controls: segmented("requests", mode, modes.map((value) => [value, value])),
    body: [...groups].map(([project, members]) => {
      const key = `${mode}/${project}`;
      return foldCard(key, members.length, !state.foldedRequests.has(key), members.map((request) => entryLine(request, {
        aside: dueMark(request, referenceDate),
        sub: request.next,
      })), members[0].project.name);
    }).join(""),
    empty: `没有${mode}的需求。`,
  };
}

// 项目：左边按项目列出所有推进项，右边直接读选中的那一件；读不出推进项的项目写明原因。
function renderProjects() {
  const { projects, progress } = state.snapshot;
  const groups = groupBy(progress, (item) => item.project.key);
  const ordered = projects.flatMap(({ key }) => groups.get(key) || []);
  // 推进项的 ID 按顺序编，资料里增删条目后会错位，所以先按项目和标题认回正在读的那一件。
  const picked = state.progress;
  const selected = ordered.find((item) => item.project.key === picked?.project.key && item.text === picked.text)
    || ordered.find(({ id }) => id === picked?.id) || ordered[0];
  state.progress = selected;
  const warningLine = (warning) => (warning ? `<span class="directory-warning">${esc(warning)}</span>` : "");
  const directory = projects.map(({ key, name, warning }) => `<section class="directory-group">
    <h2 class="directory-project"><span class="work-head-icon">${svg(ICONS.folder)}</span>${esc(name)}</h2>${warningLine(warning)}
    ${(groups.get(key) || []).map((item) => `<button class="directory-item${item === selected ? " is-active" : ""}" data-open-id="${esc(item.id)}">${esc(item.text)}${warningLine(item.warning)}</button>`).join("")}
  </section>`).join("");
  const paper = selected ? `<article class="project-paper" data-scroll="progress/${esc(selected.project.key)}/${esc(selected.text)}" tabindex="0" aria-label="推进详情">
    <header><h2>${esc(selected.text)}</h2><p>${esc(selected.project.name)}</p></header>
    ${progressDetail(selected)}
  </article>` : "";
  return {
    count: progress.length,
    body: projects.length ? `<div class="project-layout"><nav class="project-directory" data-scroll="directory" aria-label="项目推进">${directory}</nav>${paper}</div>` : "",
    empty: "没有正在推进的事。",
  };
}

function renderWork() {
  const board = state.board;
  const referenceDate = workDate();
  const { label, count, controls = "", body, lines, empty } = { tasks: renderTasks, requests: renderRequests, projects: renderProjects }[board](referenceDate);
  // 数量写在一级按钮上：在办的待办、推进中的需求、项目推进项；右上角不再重复。
  const { entries, requests, progress } = state.snapshot;
  const boards = segmented("board", board, [
    ["tasks", "待办", entries.filter((entry) => entry.kind === "task" && isDoing(entry, referenceDate)).length],
    ["requests", "需求", requests.filter((request) => request.state === "推进中").length],
    ["projects", "项目", progress.length],
  ]);
  const heading = viewHeading("", 0, controls ? `${boards}<span class="heading-divider"></span>${controls}` : boards);
  if (board === "projects" && body) show(heading + body);
  else if (!count) show(heading + emptyState(empty));
  else show(heading + (lines ? listPanel(`${board}/${label}`, lines) : viewBody(`${board}/${label}`, `<div class="work-list">${body}</div>`)));
}

function reportMap() {
  return new Map(state.snapshot.reports.map((report) => [report.day, report]));
}

function monthKey(day) { return day.slice(0, 7); }

const companyTimeDate = new Intl.DateTimeFormat("en-CA", {
  year: "numeric", month: "2-digit", day: "2-digit", timeZone: "Asia/Shanghai",
});
const companyTimeWeekdays = ["日", "一", "二", "三", "四", "五", "六"];
const twoDigits = (value) => String(value).padStart(2, "0");

function companyTimeToday() {
  const { year, month, day } = Object.fromEntries(
    companyTimeDate.formatToParts(new Date()).map(({ type, value }) => [type, value])
  );
  return `${year}-${month}-${day}`;
}

function companyTimeDayOffset(value, day) {
  return (Date.parse(value.slice(0, 10)) - Date.parse(day)) / 86400000;
}

function companyTimeHour(value, day) {
  const [hour, minute] = value.slice(11, 16).split(":").map(Number);
  return companyTimeDayOffset(value, day) * 24 + hour + minute / 60;
}

function companyTimeOffset(days) {
  return days ? `<sup class="company-time-offset" aria-label="偏移 ${days} 天">+${days}</sup>` : "";
}

function companyTimeLabel(value, day, inside = "") {
  if (!value) return "";
  return `<time datetime="${esc(value)}">${esc(value.slice(11, 16))}${companyTimeOffset(companyTimeDayOffset(value, day))}${inside}</time>`;
}

function companyTimeTrack(start, end, day, position) {
  const left = start ? position(companyTimeHour(start, day)) : null;
  const right = end ? position(companyTimeHour(end, day)) : null;
  let range = "";
  let duration = "";
  if (left !== null && right !== null) {
    range = `<line x1="${left}%" x2="${right}%" y1="50%" y2="50%"/>`;
    const minutes = (Date.parse(end) - Date.parse(start)) / 60000;
    const hours = Math.floor(minutes / 60);
    const remainder = minutes % 60;
    const midpoint = (left + right) / 2;
    duration = `<time class="company-time-duration" datetime="PT${hours}H${remainder}M" data-midpoint="${midpoint}%">${hours}h${twoDigits(remainder)}m</time>`;
  }
  const from = left !== null ? `<circle cx="${left}%" cy="50%" r="2.5"/>` : "";
  const to = right !== null ? `<circle class="is-end" cx="${right}%" cy="50%" r="2.5"/>` : "";
  return `<div class="company-time-plot">${duration}<svg class="company-time-track" aria-hidden="true" focusable="false">${range}${from}${to}</svg></div>`;
}

// 国务院办公厅放假安排（国办发明电〔2024〕12号、〔2025〕7号、〔2026〕10号）。
// 只列改变常规周一至周五作息的日期，按北京时间判断。
const companyDaysOff = new Set([
  "2025-01-01", "2025-01-28", "2025-01-29", "2025-01-30", "2025-01-31", "2025-02-03", "2025-02-04",
  "2025-04-04", "2025-05-01", "2025-05-02", "2025-05-05", "2025-06-02",
  "2025-10-01", "2025-10-02", "2025-10-03", "2025-10-06", "2025-10-07", "2025-10-08",
  "2026-01-01", "2026-01-02", "2026-02-16", "2026-02-17", "2026-02-18", "2026-02-19", "2026-02-20", "2026-02-23",
  "2026-04-06", "2026-05-01", "2026-05-04", "2026-05-05", "2026-06-19", "2026-09-25",
  "2026-10-01", "2026-10-02", "2026-10-05", "2026-10-06", "2026-10-07",
  "2027-01-01", "2027-02-05", "2027-02-08", "2027-02-09", "2027-02-10", "2027-02-11", "2027-02-12",
  "2027-04-05", "2027-05-03", "2027-05-04", "2027-05-05", "2027-06-09", "2027-09-15",
  "2027-10-01", "2027-10-04", "2027-10-05", "2027-10-06", "2027-10-07",
]);
const companyMakeupDays = new Set([
  "2025-01-26", "2025-02-08", "2025-04-27", "2025-09-28", "2025-10-11",
  "2026-01-04", "2026-02-14", "2026-02-28", "2026-05-09", "2026-09-20", "2026-10-10",
  "2027-01-31", "2027-02-14", "2027-05-08", "2027-09-26", "2027-10-09",
]);
const companyLeaveLabels = { full: "请假", am: "上午假", pm: "下午假" };

function renderCompanyTime(today = companyTimeToday()) {
  const month = state.companyTimeMonth;
  const [year, number] = month.split("-").map(Number);
  const currentMonth = monthKey(today);
  const count = month === currentMonth ? Number(today.slice(8)) : new Date(Date.UTC(year, number, 0)).getUTCDate();
  const records = state.snapshot.company_time ?? {};
  const dates = Array.from({ length: count }, (_, index) => `${month}-${twoDigits(count - index)}`);
  const hours = dates.flatMap((day) => {
    const record = records[day];
    return record ? [record.started_at, record.ended_at].filter(Boolean).map((value) => companyTimeHour(value, day)) : [];
  });
  const minHour = Math.min(8, ...hours);
  const maxHour = Math.max(28, ...hours);
  const step = Math.max(4, Math.ceil((maxHour - minHour) / 24) * 4);
  const midnight = 24;
  const first = midnight + Math.floor((minHour - midnight) / step) * step;
  const steps = Math.ceil((maxHour - first) / step);
  const position = (hour) => (hour - first) / (steps * step) * 100;
  const ticks = Array.from({ length: steps + 1 }, (_, index) => first + index * step);
  document.querySelector("#company-time-month").textContent = `${year} 年 ${number} 月`;
  document.querySelector("#company-time-axis").innerHTML = ticks.map((hour) =>
    `<span>${twoDigits((hour % 24 + 24) % 24)}${hour === midnight ? companyTimeOffset(1) : ""}</span>`
  ).join("");
  companyTimeNext.disabled = month >= currentMonth;
  const rows = document.querySelector("#company-time-rows");
  rows.innerHTML = dates.map((day, index) => {
    const weekday = new Date(day).getUTCDay();
    const { started_at: start, ended_at: end, leave } = records[day] ?? {};
    const weekend = weekday === 0 || weekday === 6;
    const rest = !start && !end && !leave && (companyDaysOff.has(day) || (weekend && !companyMakeupDays.has(day)));
    const classes = [rest ? "is-rest" : "", weekday === 0 && index > 0 ? "is-week-break" : ""].join(" ");
    const leaveText = leave ? companyLeaveLabels[leave] : "";
    const leaveMark = leave && start ? `<sup class="company-time-leave" aria-label="${leaveText}">假</sup>` : "";
    const leaveNote = leave && !start ? `<span class="company-time-leave">${leaveText}</span>` : "";
    let times;
    if (start || end) {
      times = `<td class="company-time-start">${companyTimeLabel(start, day, leaveMark)}${leaveNote}</td>
         <td class="company-time-chart">${companyTimeTrack(start, end, day, position)}</td>
         <td class="company-time-end">${companyTimeLabel(end, day)}</td>`;
    } else {
      const missing = day < today ? '<span class="company-time-missing">未记录</span>' : "";
      times = `<td class="company-time-start" colspan="3">${leaveNote || (rest ? "休息" : missing)}</td>`;
    }
    return `<tr class="${classes}">
      <th scope="row"><time datetime="${day}">${day.slice(5).replace("-", "/")}</time></th>
      <td class="company-time-weekday" aria-label="周${companyTimeWeekdays[weekday]}">${companyTimeWeekdays[weekday]}</td>
      ${times}</tr>`;
  }).join("");
  for (const duration of rows.querySelectorAll(".company-time-duration")) {
    duration.style.left = duration.dataset.midpoint;
  }
}

function changeCompanyTimeMonth(step) {
  const [year, month] = state.companyTimeMonth.split("-").map(Number);
  const next = new Date(Date.UTC(year, month - 1 + step, 1)).toISOString().slice(0, 7);
  const today = companyTimeToday();
  if (next > monthKey(today)) return;
  state.companyTimeMonth = next;
  renderCompanyTime(today);
  companyTimePane.scrollTop = 0;
  if (step > 0 && companyTimeNext.disabled) companyTimePane.focus({ preventScroll: true });
}

companyTimeTrigger.addEventListener("click", () => {
  const today = companyTimeToday();
  state.companyTimeMonth = monthKey(today);
  renderCompanyTime(today);
  companyTimeDrawer.showModal();
  companyTimePane.scrollTop = 0;
});
document.querySelector("#company-time-prev").addEventListener("click", () => changeCompanyTimeMonth(-1));
companyTimeNext.addEventListener("click", () => changeCompanyTimeMonth(1));
companyTimeDrawer.addEventListener("click", (event) => {
  if (event.target !== companyTimeDrawer) return;
  const { left, right, top, bottom } = companyTimeDrawer.getBoundingClientRect();
  if (event.clientX < left || event.clientX > right || event.clientY < top || event.clientY > bottom) {
    companyTimeDrawer.close();
  }
});

function calendarMarkup() {
  const reports = reportMap();
  const [year, month] = state.calendarMonth.split("-").map(Number);
  const first = new Date(Date.UTC(year, month - 1, 1));
  const days = new Date(Date.UTC(year, month, 0)).getUTCDate();
  const leading = (first.getUTCDay() + 6) % 7;
  const cells = Array.from({ length: leading }, () => "<span></span>");
  for (let day = 1; day <= days; day += 1) {
    const key = `${year}-${String(month).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
    const report = reports.get(key);
    cells.push(`<button class="calendar-day ${report ? "has-report" : ""} ${report?.status === "draft" ? "is-draft" : ""} ${state.reportDay === key ? "is-selected" : ""}" ${report ? `data-report-day="${key}"` : "disabled"}>${day}</button>`);
  }
  return `<aside class="calendar-panel">
    <div class="calendar-head"><h2 class="calendar-title">${year} / ${String(month).padStart(2, "0")}</h2><div class="calendar-nav"><button data-calendar-step="-1" aria-label="上个月">←</button><button data-calendar-step="1" aria-label="下个月">→</button></div></div>
    <div class="calendar-grid"><span class="weekday">一</span><span class="weekday">二</span><span class="weekday">三</span><span class="weekday">四</span><span class="weekday">五</span><span class="weekday">六</span><span class="weekday">日</span>${cells.join("")}</div>
  </aside>`;
}

function inlineMarkdown(value) {
  return esc(value)
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
}

function markdown(value) {
  const lines = String(value || "").split("\n");
  const output = [];
  let list = null;
  const closeList = () => { if (list) { output.push(`</${list}>`); list = null; } };
  lines.forEach((line) => {
    const heading = /^(#{1,3})\s+(.+)$/.exec(line);
    const bullet = /^[-*]\s+(.+)$/.exec(line);
    const ordered = /^\d+[.)]\s+(.+)$/.exec(line);
    if (heading) { closeList(); const level = heading[1].length; output.push(`<h${level}>${inlineMarkdown(heading[2])}</h${level}>`); return; }
    if (bullet || ordered) {
      const desired = bullet ? "ul" : "ol";
      if (list !== desired) { closeList(); list = desired; output.push(`<${desired}>`); }
      output.push(`<li>${inlineMarkdown((bullet || ordered)[1])}</li>`);
      return;
    }
    closeList();
    if (line.trim()) output.push(`<p>${inlineMarkdown(line)}</p>`);
  });
  closeList();
  return output.join("");
}

function renderDaily() {
  const reports = state.snapshot.reports;
  if (!reports.length) {
    show(`${viewHeading("日报", 0)}${emptyState("还没有可展示的日报。")}`);
    return;
  }
  const report = state.report;
  const paper = report ? `<article class="report-paper" data-scroll="report/${esc(report.day)}" tabindex="0" aria-label="日报正文">
    <header class="report-header"><div><h2 class="report-date">${esc(report.day)}</h2><div class="report-meta">${status(report.status)}</div></div>${state.snapshot?.published ? "" : '<button class="open-source" data-action="open-report">打开原文 ↗</button>'}</header>
    <div class="report-body">${markdown(report.body)}</div>
  </article>` : `<article class="report-paper report-skeleton" aria-label="正在读取日报"><span class="skeleton skeleton-report-date"></span><span class="skeleton skeleton-report-line"></span><span class="skeleton skeleton-report-line is-short"></span><span class="skeleton skeleton-report-line"></span></article>`;
  show(`${viewHeading("日报", reports.length)}
    <section class="daily-layout" data-scroll="daily">${calendarMarkup()}${paper}</section>`);
}

function closedNote(entry) {
  if (entry.status === "converted" && entry.ref) {
    const target = findRecord(entry.ref);
    return `${CLOSED_LABELS.converted}：${target ? target.text : entry.ref}`;
  }
  const label = entry.kind === "insight" ? "退役" : CLOSED_LABELS[entry.status] || entry.status_label;
  return entry.note ? `${label}：${entry.note}` : "";
}

// 随记和疑问是一套东西，放在同一张白卡里。
function renderNotes() {
  const open = state.noteMode === "open";
  const items = state.snapshot.entries
    .filter((entry) => ["note", "question"].includes(entry.kind) && (open ? entry.status === "open" : entry.status !== "open"))
    .sort((left, right) => (open
      ? Number(right.starred) - Number(left.starred) || momentValue(right.created_at) - momentValue(left.created_at)
      : momentValue(right.updated_at) - momentValue(left.updated_at)));
  const lines = items.map((entry) => entryLine(entry, {
    aside: projectDay(entry.project, open ? entry.logged_on : entry.updated_at),
    sub: open ? entry.context || "" : closedNote(entry),
  }));
  show(`${viewHeading(open ? "开着" : "已了结", items.length, segmented("notes", state.noteMode, [["open", "开着"], ["closed", "已了结"]]))}
    ${items.length ? listPanel(`notes/${state.noteMode}`, lines, "entry-sheet") : emptyState(open ? "没有还开着的随记和疑问。" : "还没有了结的随记和疑问。")}`);
}

function renderInsights() {
  const active = state.insightMode === "active";
  const items = state.snapshot.entries.filter((entry) => entry.kind === "insight" && ((entry.status === "open") === active));
  const lines = items.map((entry) => entryLine(entry, { sub: active ? entry.context || "" : closedNote(entry) }));
  show(`${viewHeading(active ? "留着" : "退役", items.length, segmented("insights", state.insightMode, [["active", "留着的"], ["history", "退役的"]]))}
    ${items.length ? listPanel(`insights/${state.insightMode}`, lines, "entry-sheet") : emptyState(active ? "还没有留下的洞见。" : "没有退役的洞见。")}`);
}

function render() {
  if (!state.snapshot) return;
  if (state.tab === "daily") renderDaily();
  else if (state.tab === "notes") renderNotes();
  else if (state.tab === "insights") renderInsights();
  else renderWork();
}

function detailSection(title, body) {
  if (!body) return "";
  return `<section class="detail-section"><h3>${esc(title)}</h3>${body}</section>`;
}

function findRecord(id) {
  const { entries, requests, progress } = state.snapshot;
  return entries.find((entry) => entry.id === id)
    || requests.find((entry) => entry.id === id)
    || progress.find((entry) => entry.id === id)
    || null;
}

function relatedLink(id) {
  const target = findRecord(id);
  return `<button class="related-link" data-related-id="${esc(id)}">${esc(target ? target.text : id)}</button>`;
}

function multiline(value) {
  return text(value).replaceAll("\n", "<br>");
}

// 进展：所有版本排成一条时间线，左边日期、中间竖轴串起圆点、右边那一句；最新一版在第一行，实心墨点、墨色加重，更早的空心点、低一档。
// 超过四版时只露最近三版，其余收在「更早 N 版」后面；每次打开抽屉都从收起开始。
const PROGRESS_VISIBLE = 3;

function progressSection(item) {
  const versions = [
    ...(item.note ? [{ at: item.note_at, note: item.note, current: true }] : []),
    ...(item.note_history || []),
  ];
  if (!versions.length) return "";
  const title = `<h3>${esc(item.note_label)}</h3>`;
  // 台账里没有任何日期的旧进展，照其他区块的写法只放一句。
  if (versions.every((version) => !version.at)) {
    return `<section class="detail-section is-progress">${title}<p>${multiline(versions[0].note)}</p></section>`;
  }
  const folded = versions.length > PROGRESS_VISIBLE + 1;
  const rows = versions.map((version, index) => {
    const classes = [version.current ? "is-current" : "", folded && index >= PROGRESS_VISIBLE ? "is-earlier" : ""].filter(Boolean);
    return `<li${classes.length ? ` class="${classes.join(" ")}"` : ""}>
      <time${version.at ? ` datetime="${esc(version.at)}"` : ""}>${version.at ? monthDay(version.at) : ""}</time>
      <span class="progress-dot" aria-hidden="true"></span>
      <p>${version.status_label ? `${esc(version.status_label)}：` : ""}${multiline(version.note)}</p>
    </li>`;
  }).join("");
  const toggle = folded
    ? `<div class="progress-more"><button class="progress-toggle" data-progress-toggle aria-expanded="false"><span>${earlierLabel(versions.length - PROGRESS_VISIBLE)}</span>${svg(ICONS.chevron)}</button></div>`
    : "";
  return `<section class="detail-section is-progress">${title}<ol class="progress-timeline">${rows}</ol>${toggle}</section>`;
}

function earlierLabel(count) {
  return `更早 ${count} 版`;
}

function entryDetail(item) {
  const refTitle = { converted: "转成了", done: "答案来自", dropped: "被它取代" }[item.status] || "指向";
  return `
    ${progressSection(item)}
    ${detailSection(refTitle, item.ref ? relatedLink(item.ref) : "")}
    ${detailSection("负责人", item.owner ? `<p>${text(item.owner)}</p>` : "")}
    ${detailSection(item.kind === "insight" ? "来由" : "背景", item.context ? `<p>${multiline(item.context)}</p>` : "")}
    ${detailSection("正文", item.text ? `<p>${multiline(item.text)}</p>` : "")}
    ${detailSection("记于", `<p>${esc(item.logged_on || "")}</p>`)}`;
}

function fieldSections(fields) {
  return fields.map(({ name, text: value }) => detailSection(name, `<p>${multiline(value)}</p>`)).join("");
}

function warningSection(item) {
  return item.warning ? detailSection("待核对", `<p>${esc(item.warning)}</p>`) : "";
}

// 需求的下一步和当前情况取自关联的推进项，需求登记里不另写一份。
function requestDetail(item) {
  const links = item.links.map(({ label, text: name, url }) => `<span>${label ? `${esc(label)} ` : ""}<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(name)}</a></span>`).join("");
  const linked = item.progress.map(findRecord);
  const stage = linked.flatMap(({ fields }) => ["下一步", "当前"].flatMap((name) => fields.filter((field) => field.name === name)));
  return `${warningSection(item)}
    ${detailSection("望岳", links ? `<div class="detail-links">${links}</div>` : "")}
    ${fieldSections(stage)}
    ${fieldSections(item.fields)}
    ${detailSection("项目推进", item.progress.map(relatedLink).join(""))}`;
}

function progressDetail(item) {
  return `${warningSection(item)}
    ${fieldSections(item.fields)}
    ${detailSection("对应需求", item.requests.map(({ id }) => relatedLink(id)).join(""))}`;
}

function detailStatus(item) {
  if (item.kind === "request") return item.state || "待核对";
  const showStatus = item.kind === "task" || (item.status && item.status !== "open");
  return showStatus ? item.status_label || item.status : kindLabels[item.kind];
}

function openDetail(id) {
  const item = findRecord(id);
  if (!item) return;
  const status = `<span class="detail-status${item.status === "dropped" ? " is-dropped" : ""}">${bullet(item)}<span>${esc(detailStatus(item))}</span></span>`;
  const project = item.project?.name ? `<span class="detail-project" title="${esc(item.project.name)}">${esc(item.project.name)}</span>` : "";
  const dateFormat = { chinese: true };
  let due = "";
  if (item.due) {
    due = item.live || item.kind === "request"
      ? dueMark(item, workDate(), dateFormat)
      : `<span class="due-mark" title="截止 ${esc(item.due)}">${monthDay(item.due, dateFormat)}</span>`;
  }
  const label = { request: item.code, progress: "" }[item.kind] ?? item.id;
  const body = ({ request: requestDetail, progress: progressDetail }[item.kind] || entryDetail)(item);
  drawerTitle.innerHTML = `${text(item.text)}${starMark(item)}`;
  drawerMeta.innerHTML = [status, due, project, label ? `<span class="id-label">${esc(label)}</span>` : ""]
    .filter(Boolean).join('<span class="detail-separator" aria-hidden="true">/</span>');
  drawerBody.innerHTML = body;
  drawerBody.scrollTop = 0;
  focusBeforeDrawer = document.activeElement;
  document.querySelector(".topbar").setAttribute("inert", "");
  app.setAttribute("inert", "");
  drawer.removeAttribute("inert");
  drawer.classList.add("is-open");
  drawerScrim.classList.add("is-open");
  drawer.setAttribute("aria-hidden", "false");
  drawer.querySelector(".drawer-close").focus();
}

function closeDrawer() {
  const focusId = focusBeforeDrawer?.dataset.openId;
  let focusTarget = focusBeforeDrawer;
  drawer.classList.remove("is-open");
  drawerScrim.classList.remove("is-open");
  drawer.setAttribute("aria-hidden", "true");
  drawer.setAttribute("inert", "");
  document.querySelector(".topbar").removeAttribute("inert");
  app.removeAttribute("inert");
  if (pendingSnapshotRender && state.snapshot) {
    pendingSnapshotRender = false;
    render();
    if (state.tab === "daily" && state.reportDay) loadReport(state.reportDay, { skeleton: false });
    if (focusId) {
      focusTarget = document.querySelector(`[data-open-id="${CSS.escape(focusId)}"]`);
    }
  }
  if (focusTarget?.isConnected) focusTarget.focus();
  focusBeforeDrawer = null;
}

async function loadReport(day, { skeleton = true } = {}) {
  const requestId = ++reportRequest;
  state.reportDay = day;
  if (skeleton) {
    state.calendarMonth = monthKey(day);
    state.report = null;
    if (state.tab === "daily") renderDaily();
  }
  try {
    const response = await fetch(`api/reports/${encodeURIComponent(day)}`, { cache: "no-store" });
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.error || "日报读取失败");
    if (requestId !== reportRequest || JSON.stringify(payload) === JSON.stringify(state.report)) return;
    state.report = payload;
    if (state.tab === "daily") renderDaily();
  } catch (error) {
    if (requestId !== reportRequest) return;
    state.report = { day, status: "invalid", body: `## 无法读取\n\n${error.message}` };
    if (state.tab === "daily") renderDaily();
  }
}

async function openReport() {
  if (!state.reportDay) return;
  try {
    const response = await fetch(`api/reports/${encodeURIComponent(state.reportDay)}/open`, {
      method: "POST",
      headers: { "X-LifeOS-Intent": "open-report" },
    });
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.error || "打开失败");
    showToast("已交给系统默认应用打开");
  } catch (error) {
    showToast(error.message);
  }
}

function navigateRelated(id) {
  const record = findRecord(id);
  if (!record) { showToast("没有找到关联记录"); return; }
  closeDrawer();
  requestAnimationFrame(() => openDetail(id));
}

document.addEventListener("click", (event) => {
  const tab = event.target.closest("[data-tab]");
  if (tab) { event.preventDefault(); setTab(tab.dataset.tab); return; }
  const mode = event.target.closest("[data-mode]");
  if (mode) {
    const group = mode.dataset.modeGroup;
    if (group === "board") state.board = mode.dataset.mode;
    if (group === "work") state.workMode = mode.dataset.mode;
    if (group === "requests") state.requestMode = mode.dataset.mode;
    if (group === "notes") state.noteMode = mode.dataset.mode;
    if (group === "insights") state.insightMode = mode.dataset.mode;
    render(); return;
  }
  const fold = event.target.closest("[data-fold]");
  if (fold) {
    const key = fold.dataset.fold;
    const keys = { tasks: state.expanded, requests: state.foldedRequests }[state.board];
    if (!keys.delete(key)) keys.add(key);
    render(); return;
  }
  const progressToggle = event.target.closest("[data-progress-toggle]");
  if (progressToggle) {
    const section = progressToggle.closest(".is-progress");
    const expanded = section.classList.toggle("is-expanded");
    progressToggle.setAttribute("aria-expanded", String(expanded));
    progressToggle.querySelector("span").textContent = expanded ? "收起" : earlierLabel(section.querySelectorAll(".is-earlier").length);
    return;
  }
  const open = event.target.closest("[data-open-id]");
  if (open) {
    const id = open.dataset.openId;
    // 窄屏只有目录，和其他列表一样打开抽屉；宽屏在右边直接换内容。
    if (open.matches(".directory-item") && !narrowScreen.matches) {
      state.progress = findRecord(id);
      render();
    } else openDetail(id);
    return;
  }
  const related = event.target.closest("[data-related-id]");
  if (related) { navigateRelated(related.dataset.relatedId); return; }
  const reportDay = event.target.closest("[data-report-day]");
  if (reportDay) { loadReport(reportDay.dataset.reportDay); return; }
  const calendarStep = event.target.closest("[data-calendar-step]");
  if (calendarStep) {
    const [year, month] = state.calendarMonth.split("-").map(Number);
    const next = new Date(Date.UTC(year, month - 1 + Number(calendarStep.dataset.calendarStep), 1));
    state.calendarMonth = `${next.getUTCFullYear()}-${String(next.getUTCMonth() + 1).padStart(2, "0")}`;
    renderDaily(); return;
  }
  const action = event.target.closest("[data-action]")?.dataset.action;
  if (action === "close-drawer") closeDrawer();
  if (action === "open-report") openReport();
});

document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && !companyTimeDrawer.open) closeDrawer();
});

async function refreshSnapshot({ initial = false } = {}) {
  if (snapshotRequest) return snapshotRequest;
  snapshotRequest = (async () => {
    const response = await fetch("api/snapshot", { cache: "no-store" });
    const body = await response.text();
    const payload = JSON.parse(body);
    if (!response.ok) throw new Error(payload.error || "本地账本读取失败");
    lastSnapshotAt = Date.now();
    // 内容没变就不碰页面；日期单独算进去，跨天后截止提示要更新。
    const snapshotKey = `${companyTimeToday()}\n${body}`;
    if (snapshotKey === lastSnapshotKey) {
      if (state.tab === "daily" && state.reportDay && !drawer.classList.contains("is-open")) loadReport(state.reportDay, { skeleton: false });
      return;
    }
    lastSnapshotKey = snapshotKey;
    const initializing = initial || !state.snapshot;
    state.snapshot = payload;
    companyTimeTrigger.disabled = false;
    if (companyTimeDrawer.open) renderCompanyTime();
    if (initializing) {
      const hash = window.location.hash.slice(1);
      if (TABS.includes(hash)) state.tab = hash;
      const firstReport = payload.reports.find((report) => report.readable);
      if (firstReport) {
        state.reportDay = firstReport.day;
        state.calendarMonth = monthKey(firstReport.day);
        loadReport(firstReport.day);
      } else {
        state.calendarMonth = new Date().toISOString().slice(0, 7);
      }
    }
    document.querySelectorAll(".tab").forEach((element) => {
      const active = element.dataset.tab === state.tab;
      element.classList.toggle("is-active", active);
      if (active) element.setAttribute("aria-current", "page");
      else element.removeAttribute("aria-current");
    });
    if (drawer.classList.contains("is-open")) {
      pendingSnapshotRender = true;
    } else {
      render();
      if (!initializing && state.tab === "daily" && state.reportDay) loadReport(state.reportDay, { skeleton: false });
    }
  })().finally(() => { snapshotRequest = null; });
  return snapshotRequest;
}

async function boot() {
  try {
    await refreshSnapshot({ initial: true });
  } catch (error) {
    app.innerHTML = `<section class="error-state"><div class="empty-mark">!</div><h2>无法读取 LifeOS</h2><p>${esc(error.message)}</p></section>`;
  }
}

boot();

window.setInterval(() => {
  if (!document.hidden) refreshSnapshot().catch(() => {});
}, 30000);

document.addEventListener("visibilitychange", () => {
  if (!document.hidden && Date.now() - lastSnapshotAt > 5000) {
    refreshSnapshot().catch(() => {});
  }
});
