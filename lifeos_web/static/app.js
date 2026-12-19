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
  workMode: "doing",
  closedGroup: "month",
  expanded: new Set(),
  expandedFor: null,
  noteMode: "open",
  insightMode: "active",
  reportDay: null,
  report: null,
  calendarMonth: null,
  companyTimeMonth: null,
};
let focusBeforeDrawer = null;
let reportRequest = 0;
let snapshotRequest = null;
let lastSnapshotAt = 0;
let pendingSnapshotRender = false;

const TABS = ["work", "notes", "insights", "daily"];

const labels = {
  draft: "草稿",
  confirmed: "已确认",
};

const kindLabels = { task: "待办", note: "随记", question: "疑问", insight: "洞见" };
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
  if (["open", "confirmed"].includes(value)) return "is-blue";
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

function viewHeading(label, count, controls = "") {
  return `<header class="view-heading">
    ${controls}
    <p class="view-count">${esc(label)}<b>${count}</b></p>
  </header>`;
}

function segmented(name, active, options) {
  return `<div class="segmented" role="group" aria-label="${esc(name)}">
    ${options.map(([value, label]) => `<button class="${active === value ? "is-active" : ""}" data-mode-group="${esc(name)}" data-mode="${esc(value)}" aria-pressed="${active === value ? "true" : "false"}">${esc(label)}</button>`).join("")}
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

function entryLine(entry, { aside = "", sub = "" } = {}) {
  const owner = entry.kind === "task" ? entry.owner : null;
  const badge = owner ? ownerMark(owner) : "";
  const classes = ["entry-line", `is-${entry.kind}`];
  if (["done", "converted"].includes(entry.status)) classes.push("is-done");
  if (entry.status === "dropped") classes.push("is-dropped");
  if (owner && entry.live) classes.push("is-waiting");
  return `<button class="${classes.join(" ")}" data-open-id="${esc(entry.id)}">
    ${bullet(entry)}
    <span class="entry-body"><span class="entry-text">${esc(entry.text)}</span>${starMark(entry)}${badge}${sub ? `<span class="entry-sub">${esc(sub)}</span>` : ""}</span>
    <span class="entry-aside">${aside}</span>
  </button>`;
}

function workCard(title, lines, { fold = null, icon = false, count = null } = {}) {
  const iconHtml = icon ? `<span class="work-head-icon">${svg(ICONS.folder)}</span>` : "";
  const countHtml = count !== null ? `<span class="work-group-count">${count}</span>` : "";
  const head = fold
    ? `<button class="work-head fold-toggle" data-fold="${esc(fold.key)}" aria-expanded="${fold.open}">${iconHtml}<h2 class="work-title">${esc(title)}</h2><span class="card-summary">${esc(fold.summary)}</span><span class="fold-chevron">${svg(ICONS.chevron)}</span></button>`
    : `<div class="work-head">${iconHtml}<h2 class="work-title">${esc(title)}</h2>${countHtml}</div>`;
  const body = !fold || fold.open ? `<div class="entry-lines">${lines.join("")}</div>` : "";
  return `<article class="work-card${fold && !fold.open ? " is-folded" : ""}">${head}${body}</article>`;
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

const NO_PROJECT = "无项目";

function projectTitle(task) {
  return task.project?.name || NO_PROJECT;
}

function momentValue(value) {
  const parsed = Date.parse(value || "");
  return Number.isNaN(parsed) ? 0 : parsed;
}

// 在办：自己的按简报的重要紧急顺序排在前，等别人的跟在同一个项目的最后；项目按组里最靠前的那条排。
function doingCards(tasks, referenceDate) {
  const doing = tasks.sort((left, right) => Number(!left.mine) - Number(!right.mine) || left.rank - right.rank);
  const groups = [...groupBy(doing, (task) => task.project?.key || "").entries()].map(([key, members]) => ({
    key,
    members,
    order: Math.min(...members.map((task) => (task.mine ? task.rank : task.rank + doing.length))),
  })).sort((left, right) => Number(left.key === "") - Number(right.key === "") || left.order - right.order);
  return groups.map(({ members }) => workCard(projectTitle(members[0]), members.map((task) => entryLine(task, {
    aside: dueMark(task, referenceDate),
    sub: task.status === "not_started" ? task.status_label : "",
  })), { icon: Boolean(members[0].project?.name), count: members.length }));
}

function laterCards(tasks, referenceDate) {
  const later = tasks.sort((left, right) => (left.due ?? "9999").localeCompare(right.due ?? "9999"));
  return [...groupBy(later, (task) => task.project?.key || "").entries()]
    .sort(([left], [right]) => Number(left === "") - Number(right === ""))
    .map(([, members]) => workCard(projectTitle(members[0]), members.map((task) => entryLine(task, { aside: dueMark(task, referenceDate) })), {
      icon: Boolean(members[0].project?.name),
      count: members.length,
    }));
}

// 已结束：完成和划掉放在一起，按时间（了结的月份）或按项目分组；默认只展开最近的一组。
function closedCards(tasks) {
  const closed = tasks.sort((left, right) => momentValue(right.updated_at) - momentValue(left.updated_at));
  const byMonth = state.closedGroup === "month";
  const groups = groupBy(closed, (task) => (byMonth ? String(task.updated_at).slice(0, 7) : projectTitle(task)));
  // 最近的一组变了（第一次出现分组、跨月、换分组方式）就回到默认：只展开最近的一组。
  const latest = groups.keys().next().value;
  if (latest !== state.expandedFor) {
    state.expanded = new Set(latest === undefined ? [] : [latest]);
    state.expandedFor = latest;
  }
  const ordered = [...groups.entries()].sort(([left], [right]) => (byMonth ? 0 : Number(left === NO_PROJECT) - Number(right === NO_PROJECT)));
  return ordered.map(([key, members]) => {
    const done = members.filter((task) => task.status === "done").length;
    const dropped = members.length - done;
    const [year, month] = key.split("-");
    return workCard(byMonth ? `${year} 年 ${Number(month)} 月` : key, members.map((task) => entryLine(task, {
      aside: byMonth ? projectDay(task.project, task.updated_at) : `<span>${monthDay(task.updated_at)}</span>`,
      sub: task.status === "dropped" && task.note ? `划掉：${task.note}` : "",
    })), {
      icon: !byMonth && key !== NO_PROJECT,
      fold: { key, open: state.expanded.has(key), summary: `完成 ${done}${dropped ? ` · 划掉 ${dropped}` : ""}` },
    });
  });
}

function renderWork() {
  const tasks = state.snapshot.entries.filter((entry) => entry.kind === "task");
  const mode = state.workMode;
  const referenceDate = workDate();
  const visible = tasks.filter((task) => {
    const current = task.current_from ? task.current_from <= referenceDate : task.current;
    if (mode === "doing") return current;
    if (mode === "later") return task.live && !current;
    return !task.live;
  });
  const cards = { doing: doingCards, later: laterCards, closed: closedCards }[mode](visible, referenceDate);
  const empty = { doing: "现在没有在办的待办。", later: "没有留到以后的待办。", closed: "还没有结束的待办。" }[mode];
  const controls = segmented("work", mode, [["doing", "在办"], ["later", "以后"], ["closed", "已结束"]])
    + (mode === "closed" ? `<span class="heading-divider"></span>${segmented("closed", state.closedGroup, [["month", "按时间"], ["project", "按项目"]])}` : "");
  app.innerHTML = `${viewHeading({ doing: "在办", later: "以后", closed: "已结束" }[mode], visible.length, controls)}
    ${cards.length ? `<section class="work-list">${cards.join("")}</section>` : emptyState(empty)}`;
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

const LEDGER_CATEGORIES = { work: "工作", personal: "个人", unmapped: "未映射", meeting_unassigned: "会议", meeting_pending: "未定" };
const LEDGER_CONFIDENCE = { high: "高", medium: "中", low: "低" };
const clock = (minutes) => `${Math.floor(minutes / 60)}:${String(minutes % 60).padStart(2, "0")}`;

// 时间账是日记忆旁的确定性计算结果：只按项目列时长、上下班外、来源可信度，不加解读。
function timeLedgerMarkup(ledger) {
  if (!ledger?.projects?.length) return "";
  const off = ledger.off_hours_minutes;
  const total = `合计 ${clock(ledger.total_minutes)}${off == null ? " · 上下班时间未知" : off ? ` · 上下班外 ${clock(off)}` : ""}`;
  const rows = ledger.projects.map((row) => `<tr>
    <td class="report-time-name">${esc(row.title || row.project_key || "")}</td>
    <td>${esc(LEDGER_CATEGORIES[row.category] || row.category)}</td>
    <td class="report-time-num">${clock(row.minutes)}</td>
    <td class="report-time-num">${row.off_hours_minutes ? clock(row.off_hours_minutes) : ""}</td>
    <td>${esc(LEDGER_CONFIDENCE[row.confidence] || "")}</td>
  </tr>`).join("");
  return `<section class="report-time" aria-label="时间账">
    <div class="report-time-head"><h2 class="report-time-title">时间账</h2><span>${esc(total)}</span></div>
    <table class="report-time-table"><thead><tr><th>项目</th><th>类别</th><th class="report-time-num">时长</th><th class="report-time-num">上下班外</th><th>可信度</th></tr></thead><tbody>${rows}</tbody></table>
  </section>`;
}

function renderDaily() {
  const reports = state.snapshot.reports;
  if (!reports.length) {
    app.innerHTML = `${viewHeading("日报", 0)}${emptyState("还没有可展示的日报。")}`;
    return;
  }
  const report = state.report;
  const paper = report ? `<article class="report-paper">
    <header class="report-header"><div><h2 class="report-date">${esc(report.day)}</h2><div class="report-meta">${status(report.status)}<span>${esc(report.counts.activities)} activities</span><span>·</span><span>${esc(report.counts.work_events)} work events</span></div></div>${state.snapshot?.published ? "" : '<button class="open-source" data-action="open-report">打开原文 ↗</button>'}</header>
    <div class="report-body">${markdown(report.body)}</div>
    ${timeLedgerMarkup(report.time_ledger)}
  </article>` : `<article class="report-paper report-skeleton" aria-label="正在读取日报"><span class="skeleton skeleton-report-date"></span><span class="skeleton skeleton-report-line"></span><span class="skeleton skeleton-report-line is-short"></span><span class="skeleton skeleton-report-line"></span></article>`;
  app.innerHTML = `${viewHeading("日报", reports.length)}
    <section class="daily-layout">${calendarMarkup()}${paper}</section>`;
}

function closedNote(entry) {
  if (entry.status === "converted" && entry.ref) {
    const target = findRecord(entry.ref);
    return `${CLOSED_LABELS.converted}：${target ? target.text : entry.ref}`;
  }
  const label = entry.kind === "insight" ? "退役" : CLOSED_LABELS[entry.status] || entry.status_label;
  return entry.note ? `${label}：${entry.note}` : "";
}

// 随记和疑问是一套东西：不套卡片，直接落在象牙白纸面上。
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
  app.innerHTML = `${viewHeading(open ? "开着" : "已了结", items.length, segmented("notes", state.noteMode, [["open", "开着"], ["closed", "已了结"]]))}
    ${items.length ? `<section class="entry-sheet">${lines.join("")}</section>` : emptyState(open ? "没有还开着的随记和疑问。" : "还没有了结的随记和疑问。")}`;
}

function renderInsights() {
  const active = state.insightMode === "active";
  const items = state.snapshot.entries.filter((entry) => entry.kind === "insight" && ((entry.status === "open") === active));
  const lines = items.map((entry) => entryLine(entry, { sub: active ? entry.context || "" : closedNote(entry) }));
  app.innerHTML = `${viewHeading(active ? "留着" : "退役", items.length, segmented("insights", state.insightMode, [["active", "留着的"], ["history", "退役的"]]))}
    ${items.length ? `<section class="entry-sheet">${lines.join("")}</section>` : emptyState(active ? "还没有留下的洞见。" : "没有退役的洞见。")}`;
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
  return state.snapshot.entries.find((entry) => entry.id === id) || null;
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

function openDetail(id) {
  const item = findRecord(id);
  if (!item) return;
  const showStatus = item.kind === "task" || item.status !== "open";
  const statusLabel = showStatus ? item.status_label || item.status : kindLabels[item.kind];
  const status = `<span class="detail-status${item.status === "dropped" ? " is-dropped" : ""}">${bullet(item)}<span>${esc(statusLabel)}</span></span>`;
  const project = item.project?.name ? `<span class="detail-project" title="${esc(item.project.name)}">${esc(item.project.name)}</span>` : "";
  const dateFormat = { chinese: true };
  let due = "";
  if (item.kind === "task" && item.due) {
    due = item.live
      ? dueMark(item, workDate(), dateFormat)
      : `<span class="due-mark" title="截止 ${esc(item.due)}">${monthDay(item.due, dateFormat)}</span>`;
  }
  const refTitle = { converted: "转成了", done: "答案来自", dropped: "被它取代" }[item.status] || "指向";
  const body = `
    ${progressSection(item)}
    ${detailSection(refTitle, item.ref ? relatedLink(item.ref) : "")}
    ${detailSection("负责人", item.owner ? `<p>${text(item.owner)}</p>` : "")}
    ${detailSection(item.kind === "insight" ? "来由" : "背景", item.context ? `<p>${multiline(item.context)}</p>` : "")}
    ${detailSection("正文", item.text ? `<p>${multiline(item.text)}</p>` : "")}
    ${detailSection("记于", `<p>${esc(item.logged_on || "")}</p>`)}`;
  drawerTitle.innerHTML = `${text(item.text)}${starMark(item)}`;
  drawerMeta.innerHTML = [status, due, project, `<span class="id-label">${esc(item.id)}</span>`]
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
  document.body.classList.add("drawer-open");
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
  document.body.classList.remove("drawer-open");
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
  state.calendarMonth = monthKey(day);
  if (skeleton) state.report = null;
  if (state.tab === "daily") renderDaily();
  try {
    const response = await fetch(`api/reports/${encodeURIComponent(day)}`, { cache: "no-store" });
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.error || "日报读取失败");
    if (requestId !== reportRequest) return;
    state.report = payload;
    if (state.tab === "daily") renderDaily();
  } catch (error) {
    if (requestId !== reportRequest) return;
    state.report = { day, status: "invalid", counts: { activities: 0, work_events: 0 }, body: `## 无法读取\n\n${error.message}` };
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
    if (group === "work") state.workMode = mode.dataset.mode;
    if (group === "closed") { state.closedGroup = mode.dataset.mode; state.expandedFor = null; }
    if (group === "notes") state.noteMode = mode.dataset.mode;
    if (group === "insights") state.insightMode = mode.dataset.mode;
    render(); return;
  }
  const fold = event.target.closest("[data-fold]");
  if (fold) {
    const key = fold.dataset.fold;
    if (state.expanded.has(key)) state.expanded.delete(key);
    else state.expanded.add(key);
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
  if (open) { openDetail(open.dataset.openId); return; }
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
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.error || "本地账本读取失败");
    const initializing = initial || !state.snapshot;
    state.snapshot = payload;
    companyTimeTrigger.disabled = false;
    if (companyTimeDrawer.open) renderCompanyTime();
    lastSnapshotAt = Date.now();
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
